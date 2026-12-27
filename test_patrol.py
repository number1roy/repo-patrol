import contextlib
import io
import json
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import digest as g
import hourly as h
import patrol as v


class TestPatrol(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(h, "DB", self.root / "db"))
        self.enterContext(patch.object(g, "OUT", self.root))
        self.enterContext(patch.object(g, "BASE", self.root))
        self.clock = self.enterContext(
            patch.object(h, "now", return_value=h.START + 180 * v.MINUTE)
        )
        self.db = h.connect()
        self.addCleanup(self.db.close)
        v.init(self.db)
        self.p = dict(
            number=1,
            created_at=h.START.isoformat(),
            updated_at=h.START.isoformat(),
            state="open",
            draft=False,
            title="A",
            head={"sha": "a" * 40},
            labels=[{"name": "ci-pipeline-passed"}],
            mergeable=True,
            mergeable_state={
                k: True
                for k in "branch_missing_passed non_ff_passed mr_state_passed work_in_progress_passed status_without_user_auth conflict_passed resolve_discussion_passed all_depend_merge_request_merged_passed approval_reviewers_required_passed approval_approvers_required_passed approval_testers_required_passed ci_state_passed".split()
            },
        )
        self.db.execute(
            "insert into work(kind,num,created) values('pulls','1',?)",
            (h.START.isoformat(),),
        )
        self.db.commit()
        self.notes = []
        self.enterContext(
            patch.object(h, "comments", side_effect=lambda path: list(self.notes))
        )
        self.enterContext(patch.object(h, "api", side_effect=self.api))
        self.enterContext(
            patch.object(
                v,
                "ask",
                return_value={
                    "质量": "通过",
                    "完整": True,
                    "依据": "覆盖",
                    "历史整改": "已验证",
                    "逐条整改": {
                        "a" * 40 + "/summary": {
                            "状态": "已验证",
                            "证据": "f:1 已替换旧分支并回归",
                        }
                    },
                },
            )
        )
        self.lost = False

    def api(self, path, payload=None):
        if path == "user":
            return {"login": h.USER}
        if "/files?" in path:
            return [
                {
                    "filename": "f",
                    "additions": 1,
                    "deletions": 1,
                    "patch": {"diff": "@@\n-a\n+b"},
                }
            ]
        if payload:
            assert path.endswith("/pulls/1/comments") and payload == {
                "body": "@" + h.BOT
            }
            self.note(payload["body"])
            if self.lost:
                raise RuntimeError("lost")
            return {"id": "d" + str(len(self.notes))}
        return self.p

    def note(self, body):
        i = len(self.notes) + 1
        self.notes.append(
            dict(
                id=i,
                discussion_id="d" + str(i),
                body=body,
                user=dict(login=h.USER),
                created_at=v.iso(),
            )
        )

    def summary(self, extra=""):
        self.note(
            "综合\n建议合入\n"
            + extra
            + "\n"
            + h.BOT
            + " · `"
            + self.p["head"]["sha"][:10]
            + "`\n<!-- review-twin:"
            + h.BOT
            + ":"
            + str(len(self.notes))
            + " -->"
        )

    def step(self, m=0):
        self.clock.return_value += m * v.MINUTE
        v.pull(self.db, "1")
        return v.read(self.db, "1")["status"]

    def test_time_and_ci(self):
        self.step()
        self.summary()
        self.assertEqual(self.step(9), v.WAIT)
        self.p["labels"] = [{"name": "ci-pipeline-running"}]
        self.assertEqual(self.step(1), v.CI)
        self.p["mergeable_state"]["merged_by_user_passed"] = False
        self.p["labels"] = [{"name": "ci-pipeline-passed"}]
        self.assertEqual(self.step(60), v.READY)
        self.p["mergeable_state"]["resolve_discussion_passed"] = False
        self.assertEqual(self.step(), v.MANUAL)
        self.assertEqual(len(self.notes), 2)

    def test_revision(self):
        self.step()
        self.summary()
        self.step(11)
        self.p["head"]["sha"] = "b" * 40
        self.step()
        self.step(9)
        self.assertEqual(len(self.notes), 2)
        self.step(1)
        self.step(30)
        self.assertEqual(len(self.notes), 3)
        self.p["head"]["sha"] = "a" * 40
        self.assertEqual(self.step(), v.READY)
        self.assertEqual(len(self.notes), 3)

    def test_timeout_once(self):
        self.step()
        self.step(119)
        self.assertEqual(len(self.notes), 1)
        self.step(1)
        self.assertEqual(len(self.notes), 2)
        self.assertEqual(self.step(120), v.MANUAL)
        self.step(300)
        self.assertEqual(len(self.notes), 2)

    def test_uncertain_write(self):
        self.lost = True
        with self.assertRaises(RuntimeError):
            self.step()
        self.step(15)
        self.assertEqual(len(self.notes), 1)
        self.notes.clear()
        self.assertEqual(self.step(130), v.MANUAL)

    def test_lifecycle(self):
        self.p["draft"] = True
        self.assertEqual(self.step(), v.SKIP)
        self.p.update(draft=False, state="closed")
        self.assertEqual(self.step(), v.SKIP)
        self.p.update(state="open", labels=[{"name": "approve"}, {"name": "lgtm"}])
        self.assertEqual(self.step(), v.SKIP)
        self.p["labels"] = []
        self.assertEqual(self.step(), v.WAIT)
        self.assertEqual(len(self.notes), 1)

    def test_partial(self):
        self.step()
        self.summary("12 个文件未能读取")
        self.assertEqual(self.step(11), v.MANUAL)
        self.assertFalse(v.read(self.db, "1")["done"])
        self.step(500)
        self.assertEqual(len(self.notes), 2)

    def test_diff(self):
        for row in [{"diff": ""}, {"too_large": True, "diff": "+a"}, {"diff": "+a"}]:
            with (
                patch.object(
                    h, "api", return_value=[dict(filename="x", patch=row, additions=2)]
                ),
                self.assertRaises(ValueError),
            ):
                v.files_for("1")
        body = "x" * 90000 + "结束"
        self.assertEqual(
            "".join(x[2] for b in v.chunks([("a", body)]) for x in b), body
        )

    def test_recovery(self):
        self.step()
        self.summary()
        with patch.object(v, "files_for", side_effect=ValueError("截断")):
            self.assertEqual(self.step(12), v.MANUAL)
        self.assertEqual(self.step(60), v.READY)

    def test_migration(self):
        self.note("@" + h.BOT)
        self.summary()
        v.save(
            self.db,
            "1",
            dict(head="a" * 40, comment=1, sent=v.iso(), done=True, reviewed="a" * 40),
        )
        self.assertEqual(self.step(11), v.READY)
        self.assertEqual(len(self.notes), 2)

    def test_audit(self):
        v.pull(self.db, "1", audit=True)
        self.assertFalse(self.notes)

    def test_pages(self):
        with patch.object(h, "pages", side_effect=lambda path: iter([[self.p]])):
            self.assertEqual(v.scan(self.db, h.now()), "全量")
            self.assertEqual(v.scan(self.db, h.now()), "增量")
            self.assertEqual(v.scan(self.db, h.now() + 1440 * v.MINUTE), "全量")
        prior = v.get(self.db, "scan")
        with (
            patch.object(h, "pages", side_effect=RuntimeError()),
            self.assertRaises(RuntimeError),
        ):
            v.scan(self.db, h.now() + 1500 * v.MINUTE)
        self.assertEqual(prior, v.get(self.db, "scan"))

    def test_friday(self):
        fri = h.START.replace(day=25, hour=17)
        v.save(self.db, "1", {"status": v.FIX, "reason": "<script>alert(1)</script>"})
        g.publish(self.db, fri - 1440 * v.MINUTE)
        self.assertFalse(list(self.root.glob("*.eml")))
        g.publish(self.db, fri)
        html = (self.root / "daily.html").read_text()
        self.assertIn("&lt;script&gt;", html)
        parsed = BytesParser(policy=policy.default).parsebytes(
            next(self.root.glob("*.eml")).read_bytes()
        )
        self.assertIn("周报", parsed["Subject"])
        self.assertNotIn("<script>", parsed.get_body(("html",)).get_content())
        self.assertIn("12.21 00:00", parsed.get_body(("html",)).get_content())

    def test_oversize_resume(self):
        self.step()
        self.summary()
        with patch.object(v, "DEADLINE", 0):
            self.assertEqual(self.step(12), v.READ)
        self.assertEqual(self.step(60), v.READY)
        self.assertEqual(len(self.notes), 2)

    def test_late_comment(self):
        self.step()
        self.summary()

        def changed(*args):
            self.note("new discussion")
            return {"quality": "通过", "complete": True, "summary": "OK"}

        with patch.object(v, "assess", side_effect=changed):
            self.assertEqual(self.step(12), v.WAIT)
        self.assertFalse(v.read(self.db, "1")["done"])

    def test_not_a_pass(self):
        self.step()
        self.summary()
        self.notes[-1]["body"] = self.notes[-1]["body"].replace(
            "建议合入", "不建议合入"
        )
        self.assertEqual(self.step(15), v.MANUAL)

    def test_duplicate_receipt(self):
        self.note("@" + h.BOT)
        self.summary()
        self.assertEqual(self.step(30), v.READY)
        self.assertEqual(len(self.notes), 2)

    def test_older_sha(self):
        self.step()
        self.summary()
        self.notes[-1]["body"] = self.notes[-1]["body"].replace(
            "aaaaaaaaaa", "cccccccccc"
        )
        self.assertEqual(self.step(30), v.WAIT)

    def test_issue_queue_isolation(self):
        self.db.execute(
            "insert into work(kind,num,created,data) values('issues','1',?,?)",
            (h.START.isoformat(), json.dumps({"tag": "rfc", "done": True})),
        )
        self.step()
        self.assertEqual(v.read(self.db, "1", "issues")["tag"], "rfc")

    def test_only_draft(self):
        fri = h.START.replace(day=25, hour=17)
        (self.root / "mail.json").write_text(json.dumps({"to": ["b@example.org"]}))
        with patch("subprocess.run") as run:
            g.publish(self.db, fri)
            g.publish(self.db, fri)
            run.assert_not_called()
        files = list(self.root.glob("*.eml"))
        self.assertEqual(len(files), 1)
        m = BytesParser(policy=policy.default).parsebytes(files[0].read_bytes())
        self.assertEqual(m["X-Unsent"], "1")
        self.assertEqual(m["To"], "b@example.org")
        self.assertTrue(m.get_body(("plain",)))
        self.assertTrue(m.get_body(("html",)))

    def test_old_finish_disabled(self):
        v.put(self.db, "v2_active", "1")
        with self.assertRaises(RuntimeError):
            h.act(self.db, h.argparse.Namespace(command="pr", num="1"))
        self.assertEqual(self.notes, [])

    def test_recent_update(self):
        self.p["updated_at"] = v.iso()
        self.assertEqual(self.step(), v.WAIT)
        self.assertEqual(len(self.notes), 0)
        self.step(10)
        self.assertEqual(len(self.notes), 1)

    def test_draft_refresh_protects_user_edits(self):
        fri = h.START.replace(day=25, hour=17)
        g.publish(self.db, fri)
        path = next(self.root.glob("*.eml"))
        old = path.read_bytes()
        g.refresh_daily(self.db, fri + 12 * v.MINUTE)
        self.assertNotEqual(old, path.read_bytes())
        path.write_text("edited draft")
        g.refresh_daily(self.db, fri + 20 * v.MINUTE)
        self.assertEqual(path.read_text(), "edited draft")

    def test_file_pages_repeated(self):
        page = [
            {"filename": str(i), "patch": {"diff": "+added"}, "additions": 1}
            for i in range(100)
        ]
        with (
            patch.object(h, "api", return_value=page),
            self.assertRaisesRegex(ValueError, "重复"),
        ):
            v.files_for("1")

    def test_remediation_needs_evidence(self):
        self.step()
        self.summary()
        with patch.object(
            v,
            "ask",
            return_value={"完整": True, "质量": "修改", "依据": "P1", "历史整改": "无"},
        ):
            self.assertEqual(self.step(11), v.FIX)
        self.p["head"]["sha"] = "d" * 40
        self.step()
        self.step(11)
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        self.assertEqual(g.snapshot(self.db)[0][0]["remedy"], "已验证")

    def test_ticket_approval_not_code(self):
        self.p["labels"] = [{"name": "ci-pipeline-failed"}]
        self.assertEqual(v.gates(self.p, "修改")[0], v.FIX)
        self.assertEqual(v.gates(self.p, "通过")[0], v.CI)

    def test_approval_during_read(self):
        self.step()
        self.summary()

        def approve(*args):
            self.p["labels"] = [{"name": "approve"}, {"name": "lgtm"}]
            return {"quality": "通过", "complete": True, "summary": "OK"}

        with patch.object(v, "assess", side_effect=approve):
            self.assertEqual(self.step(12), v.SKIP)

    def test_pr_number_and_sha_separate(self):
        self.note("@" + h.BOT)
        self.summary()
        self.assertEqual(self.step(15), v.READY)
        self.p["head"]["sha"] = "b" * 40
        self.step()
        self.step(10)
        self.summary()
        self.assertEqual(self.step(15), v.READY)
        data = v.read(self.db, "1")
        self.assertEqual(set(data["versions"]), {"a" * 40, "b" * 40})
        self.assertEqual([x["evidence"] for x in data["versions"].values()], [2, 4])

    def test_daily_handoff(self):
        now = h.START.replace(day=24, hour=17, minute=11)
        edge = h.hour_end(now)
        for n, delta in enumerate([-1441, -1440, -1021, -1020, -1, 0], 10):
            self.db.execute(
                "insert into work(kind,num,created,data) values('issues',?,?,?)",
                (
                    str(n),
                    (edge + delta * v.MINUTE).isoformat(),
                    json.dumps({"done": True, "tag": "bug"}),
                ),
            )
        html = g.view(self.db, "日报", now)
        self.assertIn("今天新增 0 个 PR、2 个 Issue", html)
        self.assertIn("昨晚补录 2 项", html)
        for n in (11, 12, 13, 14):
            self.assertIn("Issue #" + str(n), html)
        for n in (10, 15):
            self.assertNotIn("Issue #" + str(n), html)
        tomorrow = g.view(self.db, "日报", now + 1440 * v.MINUTE)
        self.assertIn("Issue #15", tomorrow)
        self.assertNotIn("Issue #14", tomorrow)
        self.assertNotIn("工作队列", html)
        self.assertIn("下一步优先推进", html)

    def test_live_report(self):
        now = h.START.replace(day=24, hour=17, minute=2)
        v.put(self.db, "scan", h.hour_end(now).isoformat())
        (self.root / "2026-12-24_17-00-01.md").write_text("开始")
        board = g.view(self.db, "总览", now)
        self.assertIn("巡检中", board)
        self.assertIn("工作队列", board)
        self.assertNotIn("本期趋势", board)
        self.assertIn("截止轮次尚未完成", g.view(self.db, "日报", now))

    def test_interrupt_revokes_ready(self):
        self.step()
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        self.note("需要再看")
        with (
            patch.object(
                h, "detail", side_effect=[self.p, self.p, RuntimeError("HTTP 503")]
            ),
            self.assertRaises(RuntimeError),
        ):
            self.step()
        d = v.read(self.db, "1")
        self.assertEqual(d["status"], v.MANUAL)
        self.assertFalse(d["done"])
        d["status"] = v.READY
        d["versions"][d["sha"]]["complete"] = False
        v.save(self.db, "1", d)
        self.assertEqual(g.snapshot(self.db)[0][0]["status"], v.MANUAL)

    def test_history_requires_each_proof(self):
        self.step()
        self.summary()
        with patch.object(
            v,
            "ask",
            return_value={"完整": True, "质量": "修改", "依据": "P1", "历史整改": "无"},
        ):
            self.assertEqual(self.step(11), v.FIX)
        self.p["head"]["sha"] = "b" * 40
        self.step()
        self.step(11)
        self.summary()
        with patch.object(
            v,
            "ask",
            return_value={
                "完整": True,
                "质量": "通过",
                "依据": "ok",
                "历史整改": "已验证",
            },
        ):
            self.assertEqual(self.step(11), v.MANUAL)
        self.note("复查")
        with patch.object(
            v,
            "ask",
            return_value={
                "完整": True,
                "质量": "通过",
                "依据": "ok",
                "历史整改": "未解决",
            },
        ):
            self.assertEqual(self.step(11), v.FIX)

    def test_late_recovery(self):
        fri = h.START.replace(day=25, hour=17)
        v.put(self.db, "scan", (fri - 60 * v.MINUTE).isoformat())
        g.publish(self.db, fri)
        path = self.root / "daily-2026-12-25.html"
        self.assertNotIn("#777", path.read_text())
        self.db.execute(
            "insert into work values(?,?,?,?)",
            (
                "issues",
                "777",
                (fri - 20 * v.MINUTE).isoformat(),
                v.dump(dict(done=True, replied=True)),
            ),
        )
        later = fri + 60 * v.MINUTE
        v.put(self.db, "scan", later.isoformat())
        g.reconcile(self.db, later)
        g.reconcile(self.db, later)
        self.assertIn("#777", path.read_text())
        self.assertEqual(path.read_text(), (self.root / "daily.html").read_text())
        g.publish(self.db, fri + 24 * 60 * v.MINUTE)
        daily = (self.root / "daily.html").read_text()
        self.assertIn("历史补录及更正", daily)
        self.assertEqual(daily.count("#777"), 1)
        self.assertIn("今天新增 0 个 PR、0 个 Issue", daily)

    def test_subprocess_limited(self):
        self.step()
        self.summary()
        with patch.object(
            v, "ask", side_effect=v.subprocess.CalledProcessError(1, "mock")
        ) as ask:
            for delay in [11, 1, 60, 60, 60]:
                self.assertEqual(self.step(delay), v.MANUAL)
            self.assertEqual(ask.call_count, 2)
            self.note("新材料")
            self.step()
            self.assertEqual(ask.call_count, 3)

    def test_health_breakdown(self):
        now = h.START.replace(day=25, hour=17)
        p = self.root / "2026-12-25_17-00-01.md"
        end = "结束时间 " + (now + 5 * v.MINUTE).isoformat() + " 异常项 无"
        self.assertEqual(g.run_state("两路分页完整。\n分析失败\n" + end), "部分成功")
        self.assertEqual(g.run_state("巡检中断\n" + end), "执行失败")
        self.assertEqual(g.run_state("开始"), "执行中")
        p.write_text(
            '两路分页完整。\n运行指标 {"处理":[2,2],"复核":[1,2],"报告":[1,1]}\n'
            + end.replace("无", "异常")
        )
        html = g.view(self.db, "日报", now)
        for word in ["部分成功 1", "复核完整 1/2", "处理成功 2/2", "报告生成 1/1"]:
            self.assertIn(word, html)

    def test_extra_gates(self):
        for key in "branch_missing_passed non_ff_passed mr_state_passed work_in_progress_passed".split():
            m = self.p["mergeable_state"]
            m[key] = False
            self.assertEqual(v.gates(self.p, "通过")[0], v.MANUAL)
            del m[key]
            self.assertEqual(v.gates(self.p, "通过")[0], v.MANUAL)
            m[key] = True

    def test_live_watchdog(self):
        now = h.START.replace(day=24, hour=17, minute=2)
        (self.root / "2026-12-24_17-00-01.md").write_text("开始")
        html = g.view(self.db, "总览", now)
        self.assertIn(
            'data-start="' + str(int(h.hour_end(now).timestamp() * 1000) + 1000) + '"',
            html,
        )
        self.assertIn("巡检可能停运", html)
        self.assertNotIn("checkFreshness", g.view(self.db, "日报", now))

    def test_batch_counts_analysis_failure(self):
        self.step()
        self.summary()
        self.clock.return_value += 11 * v.MINUTE
        metrics = v.counters()
        with (
            patch.object(v, "scan", return_value="全量"),
            patch.object(v, "ask", side_effect=RuntimeError("offline")),
        ):
            errors = v.batch(
                self.db, h.hour_end(h.now()), lambda *args: None, metrics=metrics
            )
        self.assertTrue(errors)
        self.assertEqual(metrics["复核"], [0, 1])
        self.assertEqual(metrics["处理"], [1, 1])

    def test_failed_publishing_recorded(self):
        def finished(db, end, log, audit, metrics):
            log("两路分页完整。")
            return []

        with (
            patch.object(v, "OUT", self.root),
            patch.object(v, "BASE", self.root),
            patch.object(v, "setup"),
            patch.object(v.cfg, "require_config"),
            patch.object(v, "batch", side_effect=finished),
            patch.object(v, "DEADLINE", None),
            patch.object(v.sys, "argv", ["test"]),
            patch.object(g, "dashboard", side_effect=OSError("offline")),
            patch.object(v.subprocess, "run"),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            v.main()
        text = (self.root / "latest.md").read_text()
        self.assertEqual(g.run_state(text), "部分成功")
        self.assertIn("报告生成失败", text)
        self.assertIn("报告生成 0/1", g.health(g.history()[1], h.START, h.now()))

    def test_missing_daily_catchup(self):
        start = h.START.replace(day=22, hour=17)
        v.put(self.db, "scan", start.isoformat())
        g.publish(self.db, start)
        now = start + 25 * 60 * v.MINUTE
        v.put(self.db, "scan", now.isoformat())
        g.reconcile(self.db, now)
        self.assertIn("修订于", (self.root / "daily-2026-12-23.html").read_text())

    def test_previous_proof_bound_to_target(self):
        ref = "a" * 40 + "/12"
        old = {ref: dict(comment=12, text="P1")}
        current = dict(remedy="已验证")
        self.assertFalse(v.fixes_verified(old, current, "b" * 40))
        current["fixes"] = v.verify_fixes(
            old,
            [
                {
                    "历史整改": "已验证",
                    "逐条整改": {ref: {"状态": "已验证", "证据": "f:2"}},
                }
            ],
            "b" * 40,
        )
        self.assertTrue(v.fixes_verified(old, current, "b" * 40))
        self.assertFalse(v.fixes_verified(old, current, "c" * 40))

    def test_scored_report_retained(self):
        self.step()
        self.summary("65/100\n需人工确认\n缺少验证材料")
        self.assertEqual(self.step(11), v.VERIFY)
        current = v.read(self.db, "1")["versions"]["a" * 40]
        self.assertEqual(current["report"]["score"], "65/100")
        self.assertEqual(current["coverage"]["analyzed"], ["f"])
        self.assertIn("缺少验证材料", g.view(self.db))

    def test_incomplete_fix(self):
        self.step()
        self.summary("12 个文件未能读取\nP1 边界问题")
        with patch.object(
            v, "ask", return_value={"完整": False, "质量": "修改", "依据": "P1 已核实"}
        ) as ask:
            self.assertEqual(self.step(11), v.FIX)
            self.assertEqual(self.step(120), v.FIX)
            self.assertEqual(ask.call_count, 1)
        self.assertTrue(v.blockers(v.read(self.db, "1"), "b" * 40))
        self.assertFalse(v.read(self.db, "1")["done"])

    def test_evidence_wait_not_failure(self):
        self.step()
        self.summary()
        with patch.object(
            v,
            "ask",
            return_value={
                "完整": False,
                "质量": "通过",
                "依据": "缺测试",
                "待补证据": ["设备回归"],
            },
        ) as ask:
            self.assertEqual(self.step(11), v.VERIFY)
            self.note("谢谢")
            self.step(61)
            self.assertEqual(ask.call_count, 1)
        self.note("提供当前提交的回归结果")
        self.assertEqual(self.step(), v.READY)

    def test_gate_refresh_reuses(self):
        self.step()
        self.summary()
        self.step(11)
        with patch.object(v, "ask", side_effect=AssertionError("重复调用")):
            self.p["labels"] = [{"name": "ci-pipeline-running"}]
            self.assertEqual(self.step(60), v.CI)
            self.p["labels"] = [{"name": "ci-pipeline-passed"}]
            self.assertEqual(self.step(60), v.READY)

    def test_base_invalidates(self):
        self.p["base"] = {"sha": "b" * 40}
        self.step()
        self.summary()
        self.step(11)
        self.p["base"]["sha"] = "c" * 40
        with patch.object(
            v, "ask", return_value={"质量": "修改", "依据": "基线变化", "完整": True}
        ) as ask:
            self.assertEqual(self.step(60), v.FIX)
            self.assertEqual(ask.call_count, 1)

    def test_successful_resume_cache(self):
        self.step()
        self.summary()
        original = v.chunks
        result = {"质量": "通过", "依据": "通过", "完整": True}
        with (
            patch.object(v, "chunks", side_effect=lambda items: original(items, 20)),
            patch.object(v, "ask", side_effect=[result, v.ContinueNextHour()]),
        ):
            self.assertEqual(self.step(11), v.READ)
        ver = v.read(self.db, "1")["versions"]["a" * 40]
        self.assertEqual(ver["coverage"]["finished"], 1)
        with (
            patch.object(v, "chunks", side_effect=lambda items: original(items, 20)),
            patch.object(v, "ask", return_value=result) as run,
        ):
            self.assertEqual(self.step(60), v.READY)
            self.assertEqual(run.call_count, ver["coverage"]["batches"] - 1)

    def test_partial_is_normal_exit(self):
        self.step()
        self.summary("需人工确认\n缺少证据")
        self.clock.return_value += 11 * v.MINUTE
        metrics = v.counters()
        with patch.object(v, "scan", return_value="增量"):
            errors = v.batch(
                self.db, h.hour_end(h.now()), lambda *args: None, metrics=metrics
            )
        self.assertEqual(errors, [])
        self.assertEqual(metrics["条目"], {"1": v.VERIFY})
        self.assertEqual(metrics["复核"], [0, 1])
        self.assertEqual(v.exit_code(errors), 0)

    def test_report_missing_does_not_pass(self):
        self.step()
        self.summary("有 1 个文件未能读取")
        self.assertEqual(self.step(11), v.VERIFY)
        self.assertEqual(len(self.notes), 2)

    def test_missing_file_is_actionable(self):
        self.step()
        self.summary()
        with patch.object(
            v.evidence,
            "collect",
            return_value=(
                {},
                dict(total=1, read=0, restored=[], missing={"f": "截断"}),
            ),
        ):
            self.assertEqual(self.step(11), v.READ)
            self.assertIn("截断", g.view(self.db))

    def test_recovery_count(self):
        self.step()
        self.summary()
        with patch.object(v, "ask", side_effect=RuntimeError("offline")):
            self.step(11)
        self.assertEqual(self.step(29), v.MANUAL)
        self.assertEqual(self.step(1), v.READY)
        current = v.read(self.db, "1")["versions"]["a" * 40]
        self.assertEqual(current["recoveries"], 1)
        self.assertNotIn("failure", current)

    def test_invalid_no_repeat(self):
        self.step()
        self.summary("仅受理")
        with patch.object(v, "ask", side_effect=AssertionError("无效报告")):
            self.assertEqual(self.step(11), v.MANUAL)
            self.step(180)
            self.assertEqual(len(self.notes), 2)

    def test_alert_change_only(self):
        now = h.now()
        alerts = {"扫描": "连续两轮"}
        self.assertEqual(v.health.changes(self.db, alerts, now), (["连续两轮"], []))
        self.assertEqual(v.health.changes(self.db, alerts, now), ([], []))
        self.assertEqual(v.health.changes(self.db, {}, now), ([], ["连续两轮"]))

    def test_three_zero_reviews(self):
        for hour in (12, 13, 14):
            end = h.START.replace(hour=hour)
            path = self.root / end.strftime("%Y-%m-%d_%H-00-00.md")
            path.write_text(
                "两路分页完整\n运行指标 "
                + v.dump(
                    {"处理": [1, 1], "复核": [0, 1], "报告": [1, 1], "技术异常": []}
                )
                + "\n结束时间 "
                + end.isoformat()
                + " 异常项 无"
            )
        self.assertIn("连续三轮", g.view(self.db))
        self.assertEqual(g.run_state(path.read_text()), "完全成功")

    def test_four_rounds_offline_no_external_writes(self):
        self.step()
        self.summary("65/100\n需人工确认\n缺少回归材料")
        self.clock.return_value += 11 * v.MINUTE
        with (
            patch.object(v, "OUT", self.root),
            patch.object(v, "BASE", self.root),
            patch.object(v, "setup"),
            patch.object(v.cfg, "require_config"),
            patch.object(v, "scan", return_value="增量"),
            patch.object(v, "DEADLINE", None),
            patch.object(v.sys, "argv", ["test"]),
            patch.object(v.subprocess, "run"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for _ in range(4):
                v.main()
                self.clock.return_value += 60 * v.MINUTE
        runs = g.history()[1]
        self.assertEqual(len(runs), 4)
        self.assertTrue(all(x[1] for x in runs))
        self.assertEqual(sum(x["分析"][1] for x in v.health.samples(runs)), 1)
        self.assertEqual(len(self.notes), 2)
        page = (self.root / "index.html").read_text()
        self.assertIn("首 4 小时 · 系统检查通过", page)
        self.assertNotIn("严重 · 连续三轮", page)
        self.assertEqual(
            [m["复核"] for m in v.health.samples(runs)],
            [[0, 1], [0, 0], [0, 0], [0, 0]],
        )
        self.assertIn("结论复用 1", page)
        self.assertIn("待补验证", (self.root / "daily.html").read_text())

    def test_read_only_writes_local_report_only(self):
        with (
            patch.object(v, "OUT", self.root),
            patch.object(v, "BASE", self.root),
            patch.object(v, "setup"),
            patch.object(v.cfg, "require_config"),
            patch.object(v, "scan", return_value="增量"),
            patch.object(v, "DEADLINE", None),
            patch.object(v.sys, "argv", ["patrol.py", "--read-only"]),
            patch.object(v.subprocess, "run"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            v.main()
        self.assertFalse(self.notes)
        self.assertIn("只读巡检", (self.root / "latest.md").read_text())
        self.assertTrue((self.root / "index.html").exists())

    def test_excluded_pull_never_polled(self):
        v.put(self.db, "excluded_pulls", v.dump(["1"]))
        issue = dict(self.p, title="同号 Issue")
        pages = lambda path: [[issue if path.startswith("issues") else self.p]]
        with (
            patch.object(h, "pages", side_effect=pages),
            patch.object(h, "detail", side_effect=AssertionError("excluded")),
            patch.object(v, "_pull") as inspect,
        ):
            for full in (True, False):
                v.scan(self.db, h.hour_end(h.now()), full)
                self.assertEqual(json.loads(v.get(self.db, "touched")), [])
            self.assertEqual(v.get(self.db, "title/issues/1"), "同号 Issue")
            self.assertTrue(v.pull(self.db, "1", only_poll=True).startswith(v.SKIP))
            self.assertEqual(
                v.batch(self.db, h.hour_end(h.now()), lambda *args: None, audit=True),
                [],
            )
            inspect.assert_not_called()

    def test_skip_management(self):
        import skip_pr as skip

        self.step()
        original = v.read(self.db, "1")["versions"]
        self.assertEqual(skip.update(self.db, "add", "#1，2 1"), ["1", "2"])
        self.assertEqual(skip.update(self.db, "add", "1"), [])
        self.assertEqual(v.read(self.db, "1")["status"], v.SKIP)
        self.assertFalse(list(h.pending(self.db)))
        self.assertIn("PR 跳过名单（2）", g.view(self.db))
        with self.assertRaises(ValueError):
            skip.update(self.db, "remove", "1 x")
        self.assertEqual(v.excluded_pulls(self.db), {"1", "2"})
        v.put(self.db, "full", h.now().date().isoformat())
        skip.update(self.db, "remove", "1、2")
        self.assertIsNone(v.get(self.db, "full"))
        self.assertEqual(v.read(self.db, "1")["versions"], original)
        self.assertEqual(v.read(self.db, "1")["status"], v.WAIT)
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        self.assertEqual(len(self.notes), 2)

    def test_skip_atomic(self):
        import skip_pr as skip

        self.db.execute(
            "CREATE TRIGGER reject_skip BEFORE UPDATE ON work BEGIN SELECT RAISE(ABORT,'test'); END"
        )
        with self.assertRaises(h.sqlite3.IntegrityError):
            skip.update(self.db, "add", "1 2")
        self.assertEqual(v.excluded_pulls(self.db), set())
        self.assertEqual(
            self.db.execute("select count(*) from changes").fetchone()[0], 0
        )

    def test_menu_releases_before_dashboard(self):
        import locks, skip_pr

        def refresh(db):
            with locks.acquire(self.root / "lock", 0):
                self.assertEqual(v.excluded_pulls(db), {"1"})

        with (
            patch.object(v, "BASE", self.root),
            patch.object(v.cfg, "require_config"),
            patch("sys.argv", ["skip_pr.py", "add", "1"]),
            patch.object(g, "dashboard", side_effect=refresh) as dashboard,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            skip_pr.main()
            dashboard.assert_called_once()

    def test_lock_timeout_and_retry(self):
        import locks

        with locks.acquire(self.root / "lock"):
            with self.assertRaises(locks.Busy):
                with locks.acquire(self.root / "lock", 0):
                    self.fail()
        with (
            patch.object(locks.fcntl, "flock", side_effect=[BlockingIOError(), None]),
            patch.object(locks.time, "sleep") as sleep,
        ):
            with locks.acquire(self.root / "lock"):
                sleep.assert_called_once()

    def test_version_conflicts_after_approval(self):
        self.p["base"] = {"sha": "c" * 40}
        self.step()
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        for metadata in (
            dict(position={"head_sha": "b" * 40}),
            dict(position={"base_sha": "b" * 40}),
            dict(commit_id="b" * 40),
        ):
            self.notes[-1].pop("position", None)
            self.notes[-1].update(metadata)
            self.assertEqual(self.step(1), v.MANUAL)

    def test_visible_objection(self):
        self.step()
        self.summary("<!-- 标记 -->\n不建议合入\nP1 未解决")
        self.assertNotEqual(self.step(11), v.READY)
        self.assertFalse(v.review_parser.parse("综合\n建议合入\n<!-- 损坏")["approval"])

    def test_preskipped_count(self):
        import skip_pr, health

        skip_pr.update(self.db, "add", "2", "重复提交")
        with patch.object(
            h,
            "pages",
            side_effect=lambda path: (
                [[dict(self.p, number=2)]] if path.startswith("pulls") else []
            ),
        ):
            v.scan(self.db, h.hour_end(h.now()), True)
        self.assertTrue(v.read(self.db, "2")["done"])
        self.assertNotIn("2", json.loads(v.get(self.db, "touched")))
        rows = g.snapshot(self.db)[0]
        self.assertIn("主动跳过 1 个", health.skip_counts(rows, h.START, h.now()))
        self.assertEqual(next(r["title"] for r in rows if r["n"] == "2"), "A")

    def test_expiry_pauses_wait(self):
        import skip_pr, health

        self.step()
        skip_pr.update(
            self.db, "add", "1", "等待确认", (h.now() + 48 * 60 * v.MINUTE).isoformat()
        )
        self.clock.return_value += 47 * 60 * v.MINUTE
        self.assertFalse(skip_pr.expire(self.db))
        self.clock.return_value += 60 * v.MINUTE
        self.assertEqual(skip_pr.expire(self.db), ["1"])
        self.assertEqual(self.step(), v.WAIT)
        self.assertEqual(len(self.notes), 1)
        rows = g.snapshot(self.db)[0]
        self.assertFalse(rows[0]["overdue"])
        self.assertFalse(health.flags([], rows, h.now()))
        self.assertEqual(v.read(self.db, "1")["paused_seconds"], 48 * 3600)

    def test_skip_backup_and_legacy(self):
        import skip_pr

        v.put(self.db, "excluded_pulls", '["42"]')
        skip_pr.update(self.db, "add", "1", "待确认")
        dest = self.root / "list.json"
        skip_pr.export_file(self.db, dest)
        skip_pr.update(self.db, "remove", "1")
        self.assertEqual(
            skip_pr.apply(self.db, "add", skip_pr.import_plan(dest)), ["1"]
        )
        self.assertEqual(skip_pr.entries(self.db)["1"]["reason"], "待确认")
        self.assertIsNone(skip_pr.entries(self.db)["42"]["until"])
        self.assertEqual(len(json.loads(v.get(self.db, "skip_history"))), 3)
        dest.write_text(
            json.dumps(dict(repository=h.ROOT, items=[dict(number=2), dict(number=-3)]))
        )
        with self.assertRaises(ValueError):
            skip_pr.import_plan(dest)

    def test_missing_file_recovers(self):
        self.step()
        self.summary()
        with patch.object(
            v.evidence,
            "collect",
            return_value=(
                {},
                dict(total=1, read=0, restored=[], missing={"f": "截断"}),
            ),
        ) as collect:
            self.assertEqual(self.step(11), v.READ)
            self.assertEqual(self.step(119), v.READ)
            collect.assert_called_once()
        self.assertEqual(self.step(1), v.READY)
        self.assertEqual(len(self.notes), 2)

    def test_negative_cache_expires(self):
        self.db.execute("insert into analysis_cache values('补读/s/f','null')")

        def collect():
            return v.evidence.collect("1", self.p, lambda t: None, self.db, "s")[1]

        with (
            patch.object(h, "api", return_value=[dict(filename="f", patch=None)]),
            patch.object(
                v.evidence,
                "rebuild",
                side_effect=[ValueError(), ValueError(), ValueError(), "@@\n-a\n+b"],
            ) as rebuild,
        ):
            for i in range(3):
                self.assertTrue(collect()["missing"])
                self.assertTrue(collect()["missing"])
                self.clock.return_value += 120 * v.MINUTE
            self.assertTrue(collect()["missing"])
            self.assertEqual(rebuild.call_count, 3)
            self.clock.return_value += 24 * 60 * v.MINUTE
            self.assertEqual(collect()["restored"], ["f"])
            self.assertEqual(collect()["restored"], ["f"])
            self.assertEqual(rebuild.call_count, 4)

    def test_missed_friday_job(self):
        fri = h.START.replace(day=25, hour=17)
        g.refresh_daily(self.db, fri)
        path = next(self.root.glob("*.eml"))
        self.assertEqual(
            BytesParser(policy=policy.default).parsebytes(path.read_bytes())[
                "X-Unsent"
            ],
            "1",
        )
        path.unlink()
        g.refresh_daily(self.db, fri + v.MINUTE)
        self.assertFalse(path.exists())

    def test_previous_verified_cache(self):
        self.step()
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        d = v.read(self.db, "1")
        ver = d["versions"][d["sha"]]
        legacy = v.fingerprint(
            [
                "v2.2",
                "A",
                None,
                {},
                d["sha"],
                None,
                2,
                [(c["id"], c["body"]) for c in self.notes],
            ]
        )
        ver.update(signature=legacy, safety_version="2.2")
        v.save(self.db, "1", d)
        with patch.object(
            v, "assess", side_effect=AssertionError("unexpected reanalysis")
        ):
            self.assertEqual(self.step(60), v.READY)
        ver = v.read(self.db, "1")["versions"][d["sha"]]
        self.assertEqual(ver["safety_version"], "2.4")
        self.assertEqual(ver["cache_signature"], legacy)

    def test_busy_dashboard_keeps_update(self):
        import locks, skip_pr

        with (
            patch.object(v, "BASE", self.root),
            patch.object(v.cfg, "require_config"),
            patch("sys.argv", ["skip_pr.py", "add", "1"]),
            locks.acquire(self.root / "digest.lock"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            skip_pr.main()
        self.assertIn("名单已保存", err.getvalue())
        self.assertEqual(v.excluded_pulls(self.db), {"1"})

    def test_malformed_html_before_footer(self):
        self.step()
        self.summary("<!-- 未闭合\n不建议合入")
        self.assertEqual(self.step(11), v.MANUAL)

    def test_v24_conflicting_verdicts(self):
        self.step()
        self.summary()
        original = self.notes[-1]["body"]
        for line in [
            "P1风险：越界",
            "P0阻塞：需处理",
            "此处p2风险",
            "不应合入",
            "暂缓合并",
            "请先修复再合入",
            "不 **建议** 合并",
            "Do not merge",
        ]:
            with self.subTest(line=line):
                self.notes[-1]["body"] = original.replace("综合", "综合\n" + line)
                self.assertNotEqual(self.step(11), v.READY)
        for line in ["<!-- P1风险 -->", "FP16", "P10", "AP1B"]:
            with self.subTest(line=line):
                self.assertTrue(
                    v.review_parser.parse("综合\n建议合入\n" + line)["approval"]
                )

    def test_latest_only_and_late_old_edit(self):
        self.step()
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        self.note("@" + h.BOT)
        self.assertEqual(self.step(1), v.WAIT)
        self.assertEqual(self.step(11), v.WAIT)
        self.assertEqual(len(self.notes), 3)
        self.summary("不应合入")
        self.notes[1]["updated_at"] = (h.now() + v.MINUTE).isoformat()
        self.assertEqual(self.step(5), v.MANUAL)
        self.assertEqual(v.read(self.db, "1")["versions"]["a" * 40]["evidence"], 4)

    def test_same_time_two_triggers(self):
        self.step()
        self.summary()
        self.note("@" + h.BOT)
        self.assertEqual(self.step(11), v.WAIT)
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        self.assertEqual(len(self.notes), 4)

    def test_retry_ignores_late_first_report(self):
        self.step()
        self.step(120)
        self.summary()
        self.notes[-1]["body"] = self.notes[-1]["body"].replace(":2 -->", ":1 -->")
        self.assertEqual(self.step(11), v.WAIT)
        self.assertEqual(self.step(120), v.MANUAL)
        self.assertEqual(len(self.notes), 3)

    def test_preserve_local_on_migration(self):
        import restore_reviews

        self.step()
        self.summary()
        self.step(11)
        before = h.sqlite3.connect(":memory:")
        self.addCleanup(before.close)
        self.db.backup(before)
        d = v.read(self.db, "1")
        a = d["versions"][d["sha"]]
        a.pop("robot_text")
        a.update(cache_signature="wrong", summary=h.BOT + " 机器人原文")
        v.save(self.db, "1", d)
        self.assertFalse(restore_reviews.recover(self.db, before))
        a["cache_signature"] = a["signature"]
        assessed = a["assessed"]
        a["assessed"] = v.iso() + "1"
        v.save(self.db, "1", d)
        self.assertFalse(restore_reviews.recover(self.db, before))
        a["assessed"] = assessed
        v.save(self.db, "1", d)
        with self.db:
            self.assertEqual(
                restore_reviews.recover(self.db, before), [("1", d["sha"])]
            )
            self.assertFalse(restore_reviews.recover(self.db, before))
        self.assertEqual(
            v.read(self.db, "1")["versions"][d["sha"]]["robot_text"],
            h.BOT + " 机器人原文",
        )
        self.step(60)
        a = v.read(self.db, "1")["versions"][d["sha"]]
        self.assertEqual(a["summary"], "覆盖")
        self.assertIn("建议合入", a["robot_text"])

    def test_durable_blocker_on_pause_and_failure(self):
        self.step()
        self.summary()
        with patch.object(
            v, "ask", return_value={"质量": "修改", "完整": True, "依据": "P1：需修复"}
        ):
            self.assertEqual(self.step(11), v.FIX)
        self.note("新增说明")
        for error, status in [
            (v.ContinueNextHour(), v.READ),
            (RuntimeError(), v.MANUAL),
        ]:
            with patch.object(v, "assess", side_effect=error):
                self.assertEqual(self.step(60), status)
            for head in ["a" * 40, "b" * 40]:
                refs = v.blockers(v.read(self.db, "1"), head)
                self.assertEqual(refs["a" * 40 + "/summary"]["text"], "P1：需修复")
        with patch.object(
            v, "ask", return_value={"质量": "通过", "完整": True, "依据": "无证据"}
        ):
            self.assertEqual(self.step(60), v.MANUAL)
        self.note("提供回归证据")
        self.assertEqual(self.step(60), v.READY)

    def test_proof_bound_to_issue_text(self):
        key = "a" * 40 + "/12"
        old = {key: dict(comment="12", text="P1 问题一")}
        cur = dict(
            remedy="已验证",
            fixes=v.verify_fixes(
                old,
                [
                    {
                        "历史整改": "已验证",
                        "逐条整改": {key: {"状态": "已验证", "证据": "f:1"}},
                    }
                ],
                "b" * 40,
            ),
        )
        old[key]["text"] = "P1 问题二"
        self.assertFalse(v.fixes_verified(old, cur, "b" * 40))

    def test_reuse_identical_batches_only(self):
        self.step()
        self.summary()
        data = {"f": "z" * 72000}

        def files(path, payload=None):
            if "/files?" in path:
                return [dict(filename="f", patch={"diff": data["f"]})]
            return self.api(path, payload)

        with (
            patch.object(h, "api", side_effect=files),
            patch.object(
                v, "ask", return_value={"质量": "通过", "完整": True, "依据": "通过"}
            ) as ask,
        ):
            self.assertEqual(self.step(11), v.READY)
            self.assertEqual(ask.call_count, 3)
            self.note("新增说明")
            self.assertEqual(self.step(60), v.READY)
            self.assertEqual(ask.call_count, 4)
            data["f"] = "X" + "z" * 71999
            self.note("新增第二条说明")
            self.step(60)
            self.assertEqual(ask.call_count, 6)
            self.p["base"] = {"sha": "e" * 40}
            self.step(60)
            self.assertEqual(ask.call_count, 9)
            self.notes[1]["body"] = self.notes[1]["body"].replace("综合", "综合评分")
            self.step(60)
            self.assertEqual(ask.call_count, 12)

    def test_resume_counters_and_alarm(self):
        self.step()
        self.summary()

        def batch():
            self.clock.return_value += 60 * v.MINUTE
            metrics = v.counters()
            with (
                patch.object(v, "METRICS", metrics),
                patch.object(v, "scan", return_value="全量"),
            ):
                v.batch(self.db, h.hour_end(h.now()), lambda *x: None, metrics=metrics)
            return metrics

        with patch.object(v, "ask", side_effect=v.ContinueNextHour):
            partial = batch()
        self.assertEqual(partial["续检中"], 1)
        done = batch()
        self.assertEqual((done["续检完成"], done["复核"]), (1, [1, 1]))
        reused = batch()
        self.assertEqual(
            (reused["结论复用"], reused["复核"], reused["分析"]), (1, [0, 0], [0, 0])
        )
        self.assertNotIn("复核", v.health.flags([reused] * 3, [], h.now()))
        self.note("变化")
        with patch.object(v, "ask", side_effect=ValueError("格式")):
            failed = batch()
        self.assertEqual(failed["复核失败"], 1)
        self.assertIn("分析", v.health.flags([failed] * 3, [], h.now()))
        self.assertIn("续检完成 1", v.health.activity([partial, done, reused, failed]))

    def test_legacy_batch_checkpoint_upgrade(self):
        self.step()
        self.summary()
        with patch.object(v, "ask", side_effect=v.ContinueNextHour):
            self.assertEqual(self.step(11), v.READ)
        d = v.read(self.db, "1")
        a = d["versions"][d["sha"]]
        files = self.api("/files?")
        group = list(
            v.chunks(
                [("f", files[0]["patch"]["diff"])]
                + [("讨论 " + str(c["id"]), c["body"]) for c in self.notes]
            )
        )[0]
        data = [d["sha"], self.p["title"], self.notes[-1]["body"], {}, group]
        key = v.fingerprint(["v2.2", a["signature"], data])
        with self.db:
            self.db.execute(
                "insert into analysis_cache values(?,?)",
                (key, v.dump({"质量": "通过", "完整": True, "依据": "旧批次"})),
            )
        with patch.object(v, "ask", side_effect=AssertionError("重复复核")):
            self.assertEqual(self.step(60), v.READY)
        self.assertEqual(
            self.db.execute(
                "select count(*) from analysis_cache where k<>?", (key,)
            ).fetchone()[0],
            1,
        )

    def test_archived_multiple_issues_and_changed_head(self):
        self.step()
        self.summary("P1风险：机器人意见")
        with patch.object(
            v,
            "ask",
            return_value={"质量": "修改", "完整": True, "依据": "本地发现越界"},
        ):
            self.assertEqual(self.step(11), v.FIX)
        self.p["head"]["sha"] = "b" * 40
        self.step()
        d = v.read(self.db, "1")
        refs = v.blockers(d, "b" * 40)
        self.assertEqual(
            {r["text"] for r in refs.values()}, {"本地发现越界", "P1风险：机器人意见"}
        )
        self.step(11)
        self.summary()
        self.assertEqual(self.step(11), v.MANUAL)
        self.assertEqual(v.blockers(v.read(self.db, "1"), "b" * 40), refs)

    def test_mixed_metric_versions(self):
        runs = []
        for i in range(2):
            m = v.counters()
            m["复核"] = [5, 5] if i == 0 else [0, 1]
            if i:
                m.update({"口径": "2.4", "结论复用": 12, "复核失败": 1})
            t = h.START + i * 60 * v.MINUTE
            path = self.root / t.strftime("%Y-%m-%d_%H-%M-%S.md")
            path.write_text(
                "两路分页完整。\n运行指标 "
                + v.dump(m)
                + "\n结束时间 "
                + t.isoformat()
                + " 异常项 无\n"
            )
            runs.append((t, True, 1, path))
        html = g.health(runs, h.START, h.now())
        self.assertIn("V2.4 复核完整 0/1", html)
        self.assertNotIn("复核完整 5/6", html)
        self.assertIn("结论复用 12", html)

    def test_v23_cached_approval_is_reparsed(self):
        self.step()
        self.summary("P1风险：必须修复")
        self.assertNotEqual(self.step(11), v.READY)
        d = v.read(self.db, "1")
        a = d["versions"][d["sha"]]
        a.update(safety_version="2.3", complete=True, quality="通过", settled=True)
        a["report"].update(approval=True, risk=[])
        d.update(status=v.READY, done=True)
        v.save(self.db, "1", d)
        self.assertEqual(g.snapshot(self.db)[0][0]["status"], v.MANUAL)
        self.assertNotEqual(self.step(60), v.READY)

    def test_changed_title_while_reviewing(self):
        self.step()
        self.summary()
        with patch.object(
            h, "detail", side_effect=[self.p, self.p, dict(self.p, title="Changed")]
        ):
            self.assertEqual(self.step(11), v.WAIT)

    def test_latest_timeout_does_not_count_cached_success(self):
        self.step()
        self.summary()
        self.assertEqual(self.step(11), v.READY)
        self.note("@" + h.BOT)
        self.assertEqual(self.step(11), v.WAIT)
        self.assertFalse(v.read(self.db, "1")["versions"]["a" * 40]["complete"])
        self.clock.return_value += 120 * v.MINUTE
        m = v.counters()
        with patch.object(v, "scan", return_value="全量"):
            v.batch(self.db, h.hour_end(h.now()), lambda *a: None, metrics=m)
        self.assertEqual(v.read(self.db, "1")["status"], v.MANUAL)
        self.assertEqual(m["结论复用"], 0)
        self.assertEqual(m["复核"], [0, 0])

    def test_changed_note_metadata_rechecks_batch(self):
        self.step()
        self.summary()
        self.note("新反馈")
        self.step(11)
        self.notes[-1]["position"] = {"head_sha": "a" * 40}
        with patch.object(
            v, "ask", return_value={"质量": "修改", "依据": "行级意见", "完整": True}
        ) as ask:
            self.assertEqual(self.step(60), v.FIX)
            ask.assert_called_once()
