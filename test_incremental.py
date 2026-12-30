"""Verify incremental reviews against full patrol state transitions."""

import unittest
from unittest.mock import patch

import health
import patrol as v
import test_patrol

OK = dict(质量="通过", 依据="检查完成", 完整=True)
FIX = dict(质量="修改", 依据="P1 越界", 完整=True)


def file(name, text="new"):
    return dict(
        filename=name,
        additions=1,
        deletions=1,
        patch=dict(diff="@@ -1 +1 @@\n-old\n+" + text, b_mode="100644"),
    )


class Incremental(unittest.TestCase):
    def setUp(self):
        t = self.t = test_patrol.TestPatrol()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.files = [file("one")]
        self.reads = 0
        self.metrics = {"分析": [0, 0]}
        self.enterContext(patch.object(v, "METRICS", self.metrics))
        self.enterContext(patch.object(v, "DEADLINE", None))
        t.p["base"] = {"sha": "b" * 40}
        t.step()
        t.summary()

        def api(path, payload=None):
            if "/files?" in path:
                self.reads += 1
                return self.files
            return t.api(path, payload)

        self.enterContext(patch.object(v.h, "api", side_effect=api))
        self.ask = self.enterContext(patch.object(v, "ask", return_value=OK))

    def version(self):
        return v.read(self.t.db, "1")["versions"]["a" * 40]

    def move(self, letter="c"):
        self.t.p["base"] = {"sha": letter * 40}
        return self.t.step(60)

    def test_baseline_and_gate(self):
        self.assertEqual(self.t.step(11), v.READY)
        self.assertEqual(self.move(), v.READY)
        self.assertEqual(self.reads, 2)
        self.assertEqual(self.metrics["跨基线复用"], 1)
        self.assertEqual(self.metrics["差异未变"], ["1"])
        self.t.p["labels"] = [{"name": "ci-pipeline-failed"}]
        self.assertNotEqual(self.move("d"), v.READY)
        self.assertNotEqual(self.t.step(60), v.READY)
        self.assertEqual(self.reads, 3)
        self.ask.assert_called_once()
        self.assertEqual(len(self.t.notes), 2)

    def test_no_feedback_of_unchanged_findings(self):
        self.ask.return_value = FIX
        self.assertEqual(self.t.step(11), v.FIX)
        self.assertEqual(self.move(), v.FIX)
        self.ask.assert_called_once()
        self.assertFalse(v.read(self.t.db, "1").get("retained"))
        self.files = [file("one", "changed")]
        self.move("d")
        self.assertTrue(v.read(self.t.db, "1")["retained"])
        self.assertTrue(self.ask.call_args.args[1][3])

    def test_partial_overlap_and_order(self):
        self.files = [file(str(i), str(i) * 25000) for i in range(3)]
        self.t.step(11)
        self.files.reverse()
        self.move()
        self.assertEqual(self.ask.call_count, 3)
        self.files[1] = file("1", "updated")
        self.move("d")
        self.assertEqual(self.ask.call_count, 4)
        self.files[1]["patch"]["b_mode"] = "100755"
        self.move("e")
        self.assertEqual(self.ask.call_count, 5)
        self.assertEqual(self.version()["coverage"]["finished"], 3)

    def test_changed_split_file(self):
        self.files = [file("large", "x" * 72000)]
        self.t.step(11)
        self.files = [file("large", "y" + "x" * 71999)]
        self.move()
        self.assertEqual(self.ask.call_count, 6)

    def test_resume_after_base_move(self):
        self.files = [file(str(i), str(i) * 25000) for i in range(5)]
        self.ask.side_effect = [OK, OK, v.ContinueNextHour()]
        self.assertEqual(self.t.step(11), v.READ)
        self.assertEqual(self.version()["coverage"]["finished"], 2)
        self.ask.side_effect = None
        self.ask.reset_mock()
        self.assertEqual(self.move(), v.READY)
        self.assertEqual(self.ask.call_count, 3)
        self.assertEqual(self.version()["coverage"]["finished"], 5)

    def test_collection_failure_cannot_pass(self):
        self.t.step(11)
        self.files = []
        self.assertEqual(self.move(), v.MANUAL)
        self.assertEqual(self.version()["execution"], "失败")
        self.assertFalse(self.version()["complete"])
        self.ask.assert_called_once()

    def test_report_changes(self):
        self.t.step(11)
        self.t.notes[-1]["body"] = self.t.notes[-1]["body"].replace("综合", "综合评分")
        self.move()
        self.assertEqual(self.ask.call_count, 2)

    def test_incomplete_hunks_never_shared(self):
        for diff in [
            "@@",
            "@@ -1,3 +1 @@\n-old\n+new",
            "@@ -1 +1 @@\n-old\n+new\n+bad",
        ]:
            self.assertFalse(v.complete_hunks(diff))
        self.assertTrue(v.complete_hunks("@@ -1 +1 @@\n-a\n+b\n@@ -9,0 +10 @@\n+c\n"))
        self.files[0]["patch"]["diff"] = "@@ -1,2 +1 @@\n-old\n+new"
        self.t.step(11)
        self.move()
        self.assertEqual(self.ask.call_count, 2)

    def test_disjoint_workload(self):
        self.assertEqual(v.workload(True, None, "a", ["基线"], "检查"), "新增PR")
        self.assertEqual(v.workload(False, "a", "b", ["基线"], "检查"), "代码更新")
        self.assertEqual(
            v.workload(False, "a", "a", ["基线", "历史问题"], "检查"), "历史问题 + 基线"
        )
        self.assertEqual(v.workload(False, "a", "a", None, "追加"), "追加续检")
        self.t.step(11)
        self.t.clock.return_value += 60 * v.MINUTE
        self.t.p["base"] = {"sha": "c" * 40}
        m = v.counters()
        with (
            patch.object(v, "METRICS", m),
            patch.object(v, "scan", return_value="增量"),
        ):
            v.batch(self.t.db, v.h.hour_end(v.h.now()), lambda *args: None, metrics=m)
        self.assertEqual(set(m["分项秒"]), {"基线"})
        self.assertEqual(sum(m["条目耗时"].values()), sum(m["分项秒"].values()))
        self.assertIn("跨基线复用 1 批", health.activity([m]))

    def test_verified_batches_never_cover_missing_file(self):
        self.files.append(dict(filename="binary", patch=None))
        with patch.object(v.evidence, "rebuild", side_effect=ValueError):
            self.assertEqual(self.t.step(11), v.READ)
            self.assertEqual(self.move(), v.READ)
        self.ask.assert_called_once()
        self.assertFalse(self.version()["complete"])
        self.assertEqual(self.metrics["可读差异未变"], ["1"])
        self.assertIn("binary", self.version()["coverage"]["missing"])
        self.files[1] = file("binary")
        self.assertEqual(self.move("d"), v.READY)
        self.assertEqual(self.ask.call_count, 2)

    def test_rebuilt_diff_rechecked(self):
        self.files[0]["patch"]["too_large"] = True
        with patch.object(
            v.evidence, "rebuild", return_value="@@ -1 +1 @@\n-old\n+new"
        ) as rebuild:
            self.t.step(11)
            self.move()
            self.ask.assert_called_once()
            rebuild.return_value = "@@ -1 +1 @@\n-old\n+other"
            self.move("d")
            self.assertEqual(rebuild.call_count, 3)
            self.assertEqual(self.ask.call_count, 2)

    def test_read_race(self):
        self.t.step(11)
        original = v.files_for

        def race(*args):
            res = original(*args)
            self.t.p = dict(self.t.p, head={"sha": "e" * 40})
            return res

        with patch.object(v, "files_for", side_effect=race):
            self.assertEqual(self.move(), v.WAIT)
        self.assertFalse(self.version()["complete"])

    def test_context_retry_survives_base_change(self):
        self.files = [file("one.py")]
        self.ask.side_effect = [dict(OK, 完整=False, 上下文缺失=["缺少上下文"]), OK]
        with (
            patch.object(v, "source_repo", return_value=self.t.root / "absent"),
            patch.object(
                v.evidence, "content", side_effect=[RuntimeError("HTTP 503"), "new\n"]
            ) as fetch,
        ):
            self.t.step(11)
            self.assertTrue(self.version()["coverage"]["pending_batches"])
            self.move()
            self.assertEqual(self.version()["coverage"]["context_success"], 1)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(self.move("b"), v.READY)
            self.assertEqual(self.ask.call_count, 2)

    def test_original_checkpoint_upgrade(self):
        self.files = [file(str(i), str(i) * 25000) for i in range(3)]
        self.ask.side_effect = [OK, v.ContinueNextHour()]
        with patch.object(v, "diff_proof", return_value={}):
            self.assertEqual(self.t.step(11), v.READ)
        self.ask.reset_mock()
        self.ask.side_effect = None
        self.t.step(60)
        self.assertEqual(self.ask.call_count, 2)
        self.move()
        self.assertEqual(self.ask.call_count, 2)

    def test_history_change_requires_review(self):
        self.t.step(11)
        d = v.read(self.t.db, "1")
        d["retained"] = {
            "d" * 40 + "/summary": dict(
                text="P1 待处理", origin="d" * 40, comment="summary"
            )
        }
        v.save(self.t.db, "1", d)
        self.assertNotEqual(self.move(), v.READY)
        self.assertEqual(self.ask.call_count, 2)
        self.assertIn("历史问题", self.metrics["重算原因"]["1"])

    def test_prompt_change_requires_review(self):
        self.t.step(11)
        with patch.object(v.engine, "TASK", v.engine.TASK + " updated"):
            self.move()
        self.assertEqual(self.ask.call_count, 2)

    def test_blocker_restored_before_retry(self):
        self.files = [file("one.py")]
        self.ask.side_effect = [dict(FIX, 完整=False, 上下文缺失=["调用点"]), OK, OK]
        with (
            patch.object(v, "source_repo", return_value=self.t.root / "none"),
            patch.object(
                v.evidence, "content", side_effect=[RuntimeError("HTTP 503"), "new\n"]
            ),
        ):
            self.assertEqual(self.t.step(11), v.FIX)
            self.assertEqual(self.move(), v.MANUAL)
        key = "a" * 40 + "/summary"
        self.assertIn(key, self.ask.call_args.args[1][3])
        self.assertEqual(self.version()["fixes"][key]["status"], "待核实")
        self.assertEqual(self.t.step(60), v.MANUAL)

    def test_missing_checkpoint_must_verify_held_blocker(self):
        self.ask.return_value = FIX
        self.t.step(11)
        self.t.db.execute("delete from analysis_cache")
        self.ask.side_effect = [v.ContinueNextHour(), OK, OK]
        self.assertEqual(self.move(), v.READ)
        self.assertEqual(self.t.step(60), v.MANUAL)
        self.assertIn("a" * 40 + "/summary", self.ask.call_args.args[1][3])

    def test_verified_blocker_can_pass(self):
        key = "a" * 40 + "/summary"
        self.ask.side_effect = [
            FIX,
            OK,
            dict(
                OK,
                历史整改="已验证",
                逐条整改={key: dict(状态="已验证", 证据="one:1 边界已核实")},
            ),
        ]
        self.t.step(11)
        with patch.object(v.engine, "TASK", v.engine.TASK + " changed"):
            self.assertEqual(self.move(), v.READY)
        self.assertIn(key, self.ask.call_args.args[1][3])
        self.assertEqual(self.version()["fixes"][key]["status"], "已验证")

    def finish_batch(self):
        self.t.clock.return_value += 60 * v.MINUTE
        m = v.counters()
        with (
            patch.object(v, "METRICS", m),
            patch.object(v, "scan", return_value="增量"),
        ):
            self.assertFalse(
                v.batch(self.t.db, v.h.hour_end(v.h.now()), lambda *a: None, metrics=m)
            )
        return m

    def pause_batch(self):
        self.files = [file(str(i), str(i) * 25000) for i in range(4)]
        self.ask.side_effect = [OK, OK, v.ContinueNextHour()]
        self.assertEqual(self.t.step(11), v.READ)
        self.ask.side_effect = None
        self.t.p["base"] = {"sha": "c" * 40}

    def test_cross_base_finish_once(self):
        self.pause_batch()
        m = self.finish_batch()
        self.assertEqual((m["跨基线复用"], m["续检完成"]), (2, 1))
        self.assertEqual(self.finish_batch()["续检完成"], 0)

    def test_unrelated_cached_batches_not_resume(self):
        self.pause_batch()
        self.files[0] = file("0", "a" * 25000)
        self.files[1] = file("1", "b" * 25000)
        self.assertEqual(self.finish_batch()["续检完成"], 0)

    def test_collision_and_legacy_plan(self):
        name = "讨论 " + str(self.t.notes[-1]["id"])
        self.files = [file(name)]
        v.put(self.t.db, "分组/1/" + "a" * 40, v.dump([[[name, 0]]]))
        self.assertEqual(self.t.step(11), v.READY)
        self.assertEqual(self.version()["coverage"]["analyzed"], [name])
        parts = [block for call in self.ask.call_args_list for block in call.args[1][4]]
        self.assertEqual(len(parts), len(self.t.notes) + 1)
        self.assertEqual(len({block[0] for block in parts}), len(parts))
        calls = self.ask.call_count
        self.assertEqual(self.move(), v.READY)
        self.assertEqual(self.ask.call_count, calls)

    def test_same_signature_restart_is_not_resume(self):
        self.pause_batch()
        self.t.p["base"] = {"sha": "b" * 40}
        self.t.db.execute("delete from analysis_cache")
        self.assertEqual(self.finish_batch()["续检完成"], 0)

    def test_same_base_context_retry_requires_history(self):
        self.files = [file("one.py")]
        self.ask.side_effect = [dict(FIX, 完整=False, 上下文缺失=["调用点"]), OK, OK]
        with (
            patch.object(v, "source_repo", return_value=self.t.root / "none"),
            patch.object(
                v.evidence, "content", side_effect=[RuntimeError("HTTP 503"), "new\n"]
            ),
        ):
            self.assertEqual(self.t.step(11), v.FIX)
            self.assertEqual(self.t.step(60), v.MANUAL)
        self.assertIn("a" * 40 + "/summary", self.ask.call_args.args[1][3])

    def test_replaced_cache_result_does_not_clear_blocker(self):
        self.ask.return_value = FIX
        self.t.step(11)
        self.t.db.execute(
            "update analysis_cache set v=? where v=?", (v.dump(OK), v.dump(FIX))
        )
        self.ask.return_value = OK
        self.assertEqual(self.move(), v.MANUAL)
        self.assertIn("a" * 40 + "/summary", self.ask.call_args.args[1][3])

    def test_collision_without_manifest(self):
        name = "讨论 " + str(self.t.notes[-1]["id"])
        self.files = [file(name)]
        self.t.p.pop("base")
        self.assertEqual(self.t.step(11), v.READY)
        names = [name for name, _, _ in self.ask.call_args.args[1][4]]
        self.assertEqual(names.count(name), 1)
        self.assertIn("/" + name, names)
