"""Regression cases for pagination, decision provenance and read-only monitoring."""

import json
import sqlite3
import unittest
from unittest.mock import patch

import digest
import evidence
import health
import hourly as h
import patrol as v
import review_engine as engine
import review_parser as parser
import test_patrol


def rows(start, count):
    return [
        dict(filename=f"src/{i}", patch="+line", additions=1)
        for i in range(start, start + count)
    ]


class Pages(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        v.init(self.db)
        self.p = dict(head={"sha": "a" * 40}, base={"sha": "b" * 40})

    def collect(self):
        return evidence.collect("1", self.p, v.budget, self.db, "sig")

    def test_declared_count(self):
        for count in [99, 100, 156]:
            self.p["changed_files"] = count
            with patch.object(h, "api", return_value=rows(0, count)) as api:
                self.assertEqual(self.collect()[1]["total"], count)
                api.assert_called_once()
            self.db.execute("delete from pending_pages")

    def test_chunked(self):
        self.p["changed_files"] = 156
        with patch.object(h, "api", side_effect=[rows(0, 100), rows(100, 56)]):
            self.assertEqual(self.collect()[1]["total"], 156)

    def test_oversize_without_count(self):
        files = rows(0, 156)
        with patch.object(
            h, "api", side_effect=[files, dict(truncated=False, files=files)]
        ) as api:
            self.assertEqual(len(self.collect()[0]), 156)
            self.assertIn(
                "/compare/" + "b" * 40 + "..." + "a" * 40, api.call_args.args[0]
            )

    def test_bad_compare(self):
        files = rows(0, 156)
        for data in [
            dict(truncated=True, files=files),
            dict(files=files),
            dict(truncated=False, files=rows(1, 156)),
        ]:
            with (
                patch.object(h, "api", side_effect=[files, data]),
                self.assertRaises(evidence.PageError),
            ):
                self.collect()
            self.assertEqual(
                self.db.execute("select count(*) from pending_pages").fetchone()[0], 0
            )

    def test_repeated_page_with_and_without_proof(self):
        page = rows(0, 100)
        for ok in (False, True):
            with patch.object(
                h, "api", side_effect=[page, page, dict(truncated=not ok, files=page)]
            ):
                if ok:
                    self.assertEqual(len(self.collect()[0]), 100)
                else:
                    with self.assertRaisesRegex(evidence.PageError, "重复"):
                        self.collect()

    def test_overlap_and_partial(self):
        self.p["changed_files"] = 156
        for response, code in [
            ([rows(0, 100), rows(90, 56)], "PAGE_OVERLAP"),
            ([rows(0, 99)], "COUNT_MISMATCH"),
            ([rows(0, 100), rows(0, 100)], "PAGE_REPEATED"),
            ([rows(0, 3) * 2], "PAGE_DUPLICATE"),
            ([[dict(filename="../bad")]], "FILE_LIST_INVALID"),
        ]:
            with (
                patch.object(h, "api", side_effect=response),
                self.assertRaises(evidence.PageError) as e,
            ):
                self.collect()
            self.assertEqual(e.exception.detail["code"], code)

    def test_poisoned_cache_is_purged_only_for_this_pr(self):
        with (
            patch.object(h, "api", side_effect=[rows(0, 100), v.ContinueNextHour]),
            self.assertRaises(v.ContinueNextHour),
        ):
            self.collect()
        self.db.execute(
            "insert into pending_pages select num,sig,2,body from pending_pages"
        )
        self.db.execute("insert into pending_pages values('2','sig',1,'[]')")
        self.p["changed_files"] = 156
        with (
            patch.object(h, "api", side_effect=AssertionError),
            self.assertRaises(evidence.PageError) as err,
        ):
            self.collect()
        self.assertTrue(err.exception.detail["cached"])
        self.assertEqual(
            self.db.execute("select num from pending_pages").fetchall(), [("2",)]
        )
        with patch.object(h, "api", return_value=rows(0, 156)):
            self.assertEqual(len(self.collect()[0]), 156)


class Workflow(unittest.TestCase):
    def setUp(self):
        self.t = t = test_patrol.TestPatrol()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.db = t.db
        self.enterContext(patch.object(v, "DEADLINE", None))
        self.enterContext(patch.object(v, "OPTIONS", {}))

    def current(self):
        return v.read(self.db, "1")["versions"]["a" * 40]

    def test_gate_conflicts(self):
        self.t.step()
        self.t.summary()
        v.OPTIONS.update(waiting_labels=["queue"], blocking_labels=["hold"])
        for label, state in [
            ("pr-audit-failed", v.MANUAL),
            ("hold", v.MANUAL),
            ("queue", v.CI),
            ("pr-audit-running", v.CI),
            ("ci-pipeline-failed", v.CI),
            ("docs-ci-pipeline-failed", v.MANUAL),
            ("ok", v.READY),
        ]:
            self.t.p["labels"] = [{"name": "ci-pipeline-passed"}, {"name": label}]
            self.assertEqual(self.t.step(11), state)

    def test_quality_not_in_platform(self):
        self.t.step()
        self.t.summary()
        with patch.object(
            v, "ask", return_value=dict(质量="修改", 完整=True, 依据="问题")
        ):
            self.assertEqual(self.t.step(11), v.FIX)
        self.assertEqual(self.current()["gate"], "平台门禁通过")
        self.assertNotIn("代码及门禁通过", digest.view(self.db))

    def test_resolved_and_mixed(self):
        for line in [
            "不存在未覆盖项",
            "已解决全部问题，无未解决项",
            "建议材料：缺少可选截图，不影响合入",
        ]:
            p = parser.parse("综合\n" + line + "\n建议合入")
            self.assertTrue(p["approval"])
            for tail in [
                "，仍存在问题",
                "\nP1 未解决",
                "\n未提供性能测试",
                "\n暂缓合入",
            ]:
                self.assertFalse(
                    parser.parse("综合\n" + line + tail + "\n建议合入")["approval"]
                )

    def test_provenance(self):
        result = dict(
            完整=False,
            质量="通过",
            依据="原因",
            必要证据=["缺少测试", "需实测性能"],
            上下文缺失=["缺少源码"],
        )
        report = parser.parse("综合\n缺少测试\n建议材料：缺少可选截图，不影响合入")
        cov = dict(total=0, pending_batches=[1], context_attempts=2, context_success=1)
        combined = engine.combine(report, [result], cov)
        a = engine.provenance(
            report,
            [result],
            {"ref": dict(text="历史", status="待核实")},
            "abc",
            cov,
            combined,
        )
        self.assertEqual(a["evidence_stats"]["新增阻塞项"], 2)
        self.assertEqual(a["evidence_stats"]["补读成功"], 1)
        items = a["evidence_items"]
        self.assertEqual(
            {x["source"] for x in items}, {"原始报告", "本机复核", "历史整改"}
        )
        self.assertEqual([x["text"] for x in items if x["automatic"]], ["缺少源码"])
        self.assertEqual(len([x for x in items if not x["blocking"]]), 1)

    def test_approved_watch(self):
        self.t.p["labels"] = [
            dict(name=x)
            for x in ("approved", "lgtm", "ci-pipeline-passed", "pr-audit-failed")
        ]
        self.assertEqual(self.t.step(), v.SKIP)
        self.assertIn("pr-audit-failed", digest.view(self.db))
        self.t.p["labels"].pop()
        self.t.step()
        self.assertIn("待维护者确认", digest.view(self.db))
        self.assertFalse(self.t.notes)
        self.t.p["state"] = "merged"
        self.t.step()
        self.assertNotIn("approval_watch", v.read(self.db, "1"))

    def test_persistent_alert(self):
        self.t.step()
        self.t.summary()
        with patch.object(
            v,
            "files_for",
            side_effect=evidence.PageError("PAGE_REPEATED", "重复", 2, True),
        ):
            self.t.step(11)
            self.t.step(60)
        self.t.step(60)
        alarms = health.flags([], digest.snapshot(self.db)[0], h.now())
        self.assertIn("PAGE_REPEATED", alarms["故障/1"])
        self.assertIn("重试耗尽", digest.view(self.db))
        self.t.note("材料更新")
        self.t.step(60)
        self.assertNotIn(
            "故障/1", health.flags([], digest.snapshot(self.db)[0], h.now())
        )

    def test_legacy_read_only(self):
        v.OPTIONS["include_active_legacy_pr"] = True
        old = dict(
            self.t.p,
            created_at=(h.START - v.MINUTE).isoformat(),
            updated_at=v.iso(),
            title="<x>",
            number=22,
        )
        v.put(self.db, "excluded_pulls", '["23"]')
        with patch.object(
            h,
            "pages",
            side_effect=[
                [],
                [
                    [
                        old,
                        dict(old, number=23),
                        dict(
                            old,
                            number=24,
                            updated_at=(h.now() - h.timedelta(days=20)).isoformat(),
                        ),
                    ]
                ],
            ],
        ):
            v.scan(self.db, h.now(), True)
        with patch.object(h, "api", return_value=old) as api:
            v.track_legacy(self.db, {"23"})
            api.assert_called_once_with(h.ROOT + "/pulls/22")
        self.assertEqual(list(json.loads(v.get(self.db, "历史跟踪"))), ["22"])
        self.assertEqual(self.db.execute("select num from work").fetchall(), [("1",)])
        self.assertIn("&lt;x&gt;", digest.view(self.db))

    def test_spare_round(self):
        self.t.step()
        self.t.summary()
        self.t.clock.return_value += 60 * v.MINUTE
        m = v.counters()
        good = dict(质量="通过", 完整=True, 依据="好")
        with (
            patch.object(v, "scan", return_value="全量"),
            patch.object(v, "DEADLINE", v.time.monotonic() + 1500),
            patch.object(v, "METRICS", m),
            patch.object(
                v,
                "files_for",
                side_effect=lambda *args: (
                    {"a": "x" * 40000},
                    dict(total=1, missing={}, restored=[], read=1),
                ),
            ),
            patch.object(
                v, "ask", side_effect=[good, v.ContinueNextHour(), good]
            ) as ask,
        ):
            self.assertFalse(v.batch(self.db, h.now(), lambda *a: None, metrics=m))
        self.assertEqual(m["追加续检"], ["1"])
        self.assertEqual(m["执行完成"], [1, 1])
        self.assertEqual(m["续检中"], 0)
        self.assertEqual(ask.call_count, 3)
        self.assertFalse(v.EXTRA)

    def test_reserve_and_fairness(self):
        for i in range(2, 6):
            d = dict(
                status=v.READ,
                sha="a",
                versions=dict(
                    a=dict(
                        last_extra="later" if i == 2 else "",
                        execution="待续检",
                        coverage=dict(finished=1),
                    )
                ),
            )
            self.db.execute(
                "insert into work values('pulls',?,?,?)", (str(i), v.iso(), v.dump(d))
            )
        m = {"延后原因": dict.fromkeys("2345"), "追加续检": []}

        def run(n, phase):
            self.assertTrue(v.EXTRA)
            self.assertEqual(phase, "追加")
            yield from ()

        with patch.object(v, "remaining", return_value=539):
            v.spare_round(self.db, m, run)
        self.assertEqual(m["追加续检"], [])
        with patch.object(v, "remaining", return_value=800):
            v.spare_round(self.db, m, run)
        self.assertEqual(m["追加续检"], ["3", "4", "5"])

    def test_optional_section_is_narrow(self):
        text = "综合\n### 建议材料\n- 缺少可选截图，不影响合入\n建议合入"
        self.assertTrue(parser.parse(text)["approval"])
        self.assertFalse(parser.parse(text.replace("建议材料", "必要证据"))["approval"])
        self.assertFalse(parser.parse(text.replace("截图", "性能测试"))["approval"])
        self.assertFalse(
            parser.parse(text + "\n无未解决项，但未提供回归测试")["approval"]
        )

    def test_spare_round_no_double_deferral_or_trigger(self):
        self.t.step()
        self.t.summary()
        self.t.clock.return_value += 60 * v.MINUTE
        m = v.counters()
        good = dict(质量="通过", 完整=True, 依据="好")
        with (
            patch.object(v, "scan", return_value="全量"),
            patch.object(v, "DEADLINE", v.time.monotonic() + 1500),
            patch.object(v, "METRICS", m),
            patch.object(
                v,
                "files_for",
                side_effect=lambda *args: (
                    {"a": "x" * 40000},
                    dict(total=1, missing={}, restored=[], read=1),
                ),
            ),
            patch.object(
                v, "ask", side_effect=[good, v.ContinueNextHour(), v.ContinueNextHour()]
            ),
        ):
            self.assertFalse(v.batch(self.db, h.now(), lambda *a: None, metrics=m))
        self.assertEqual(self.current()["deferrals"], 1)
        self.assertEqual(m["执行完成"], [0, 1])
        self.assertEqual(m["续检中"], 1)
        self.assertEqual(len(self.t.notes), 2)

    def test_legacy_disabled_and_excluded(self):
        old = dict(
            self.t.p,
            created_at=(h.START - v.MINUTE).isoformat(),
            updated_at=v.iso(),
            number=22,
        )
        with patch.object(h, "pages", side_effect=[[], [[old]]]):
            v.scan(self.db, h.now(), True)
        self.assertEqual(json.loads(v.get(self.db, "历史跟踪")), {})
        v.put(self.db, "历史跟踪", v.dump({"22": dict(title="x", status="待确认")}))
        with patch.object(h, "api", side_effect=AssertionError):
            v.track_legacy(self.db, {"22"})

    def test_supplementary_metrics(self):
        m = {
            "口径": "2.7",
            "执行完成": [1, 1],
            "代码覆盖": [1, 1],
            "证据充分": [0, 1],
            "证据归因": {"报告缺口": 1, "补读尝试": 3, "补读成功": 2},
        }
        page = health.activity([dict(m, 口径="2.6"), m])
        self.assertIn("报告缺口 1/1", page)
        self.assertIn("重试读取成功 2/3", page)
        self.assertIn("证据充分 0/2", page)
