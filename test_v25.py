import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_context as context
import review_engine as engine
import health
import patrol as v
import review_parser
import test_patrol


def output(**updates):
    result = dict(
        质量="通过",
        依据="已复核",
        完整=True,
        历史整改="无",
        逐条整改=[],
        必要证据=[],
        建议材料=[],
        上下文缺失=[],
    )
    result.update(updates)
    return result


def cli(text):
    return subprocess.CompletedProcess([], 0, stdout=text)


class V25(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        v.init(self.db)
        self.enterContext(patch.object(v, "DEADLINE", None))
        self.enterContext(patch.object(v, "METRICS", {"分析": [0, 1]}))

    def ask(self):
        return v.ask(
            engine.TASK, ["a", "title", "report", {}, []], location="PR 1 批次 1/1"
        )

    def test_schema_contract(self):
        def invoke(cmd, **kwargs):
            path = Path(cmd[cmd.index("--output-schema") + 1])
            self.assertEqual(json.loads(path.read_text()), engine.REVIEW)
            self.assertFalse(engine.REVIEW["additionalProperties"])
            self.assertEqual(kwargs["timeout"], 240)
            return cli(json.dumps(output()))

        with patch.object(v.subprocess, "run", side_effect=invoke):
            self.assertEqual(self.ask()["质量"], "通过")

    def test_issue_contract(self):
        with patch.object(
            v.subprocess, "run", side_effect=[cli("bad"), cli('{"tag":"bug"}')]
        ) as run:
            self.assertEqual(v.ask("分类", [])["tag"], "bug")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(v.METRICS["分析"], [0, 1])

    def test_bad_json_repaired_without_disclosing(self):
        with patch.object(
            v.subprocess, "run", side_effect=[cli("SECRET"), cli(json.dumps(output()))]
        ) as run:
            self.ask()
            self.assertEqual(run.call_count, 2)
            self.assertEqual(len(v.METRICS["格式恢复"]), 1)
            self.assertNotIn("SECRET", str(v.METRICS))
            self.assertNotIn("SECRET", run.call_args.kwargs["input"])

    def test_format_exhaustion(self):
        with patch.object(
            v.subprocess, "run", return_value=cli(json.dumps(output(完整="true")))
        ) as run:
            with self.assertRaisesRegex(engine.Invalid, "完整"):
                self.ask()
            self.assertEqual(run.call_count, 2)
            self.assertEqual(len(v.METRICS["格式诊断"]), 2)

    def test_invalid_fields(self):
        for value in [
            output(依据=" "),
            output(质量="可合入"),
            output(必要证据=[{}]),
            output(额外="x"),
            output(逐条整改={}),
            [],
            {},
        ]:
            with self.subTest(value=value), self.assertRaises(engine.Invalid):
                engine.decode(json.dumps(value), engine.REVIEW, {})
        with self.assertRaises(engine.Invalid):
            engine.decode('{"tag":"a","tag":"b"}', engine.ISSUE, {})

    def test_issue_identifiers(self):
        item = dict(编号="key", 状态="已验证", 证据="f:2")
        for entries in [
            [],
            [item, item],
            [dict(item, 编号="unknown")],
            [dict(item, 证据="")],
        ]:
            with self.assertRaises(engine.Invalid):
                engine.decode(
                    json.dumps(output(逐条整改=entries)), engine.REVIEW, {"key": {}}
                )
        r = engine.decode(
            json.dumps(output(逐条整改=[item], 历史整改="已验证")),
            engine.REVIEW,
            {"key": {}},
        )
        self.assertEqual(r["逐条整改"]["key"]["证据"], "f:2")

    def test_dynamic_timeout(self):
        with (
            patch.object(v, "DEADLINE", 1000),
            patch.object(v.time, "monotonic", return_value=900),
        ):
            self.assertEqual(v.ai_timeout(), 90)
            with patch.object(
                v.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["codex"], 90),
            ) as run:
                with self.assertRaises(v.ContinueNextHour):
                    self.ask()
                run.assert_called_once()

    def test_budget_limits_retry(self):
        with (
            patch.object(v, "DEADLINE", 1000),
            patch.object(v.time, "monotonic", return_value=928),
            patch.object(v.subprocess, "run", return_value=cli("bad")) as run,
        ):
            with self.assertRaises(engine.Invalid):
                self.ask()
            run.assert_called_once()
        with (
            patch.object(v, "DEADLINE", 1000),
            patch.object(v.time, "monotonic", return_value=931),
        ):
            with self.assertRaises(v.ContinueNextHour):
                v.ai_timeout()

    def test_queue_rotation(self):
        waiting = dict(attempts=[1], deferrals=2, deferred_since="a")
        ordinary = dict(attempts=[1], execution="待续检", deferred_since="b")
        self.assertLess(v.queue_priority(waiting), v.queue_priority(ordinary))
        self.assertLess(
            v.queue_priority(waiting),
            v.queue_priority(dict(waiting, deferred_since="b")),
        )
        with (
            patch.object(v, "DEADLINE", 5000),
            patch.object(v.time, "monotonic", return_value=1000),
        ):
            for wait, cap in [(0, 300), (2, 480)]:
                with v.analysis_window({}, dict(report={"count": 0}, deferrals=wait)):
                    self.assertEqual(v.DEADLINE, 1000 + cap)
        with (
            patch.object(v, "DEADLINE", 1300),
            patch.object(v.time, "monotonic", return_value=1000),
        ):
            with v.analysis_window({}, dict(report={"count": 0})):
                self.assertEqual(v.DEADLINE, 1120)

    def aggregate(self, *items, missing=False):
        results = [
            engine.decode(json.dumps(output(**r)), engine.REVIEW, {}) for r in items
        ]
        return engine.combine(
            review_parser.parse("综合\n建议合入"),
            results,
            dict(
                total=1,
                missing={"f": "x"} if missing else {},
                analyzed=["f"],
                finished=len(items),
                batches=len(items),
            ),
        )

    def test_optional_vs_required(self):
        r = self.aggregate({"建议材料": ["补充统计"]})
        self.assertTrue(r["complete"])
        self.assertTrue(r["code_reviewed"])
        r = self.aggregate(
            {"建议材料": ["补充统计"]},
            {"必要证据": ["补充统计。", "补充统计"], "上下文缺失": ["缺调用方"]},
        )
        self.assertTrue(r["code_reviewed"])
        self.assertFalse(r["complete"])
        self.assertEqual(r["materials"]["建议材料"], [])
        self.assertEqual(len(r["gaps"]), 2)

    def test_incomplete_never_grants_approval(self):
        for r in [
            self.aggregate({}, missing=True),
            self.aggregate({"完整": False}),
            self.aggregate({"上下文缺失": ["调用方"]}),
        ]:
            self.assertFalse(r["complete"])
            self.assertIsNotNone(
                v.verdict.resolve(
                    dict(r, report={"approval": True}), True, v.MANUAL, v.FIX
                )
            )

    def test_cross_batch_conflicts(self):
        result = engine.combine(
            review_parser.parse("综合\n建议合入"),
            [
                output(逐条整改={"k": {"状态": s}}, 质量=q)
                for s, q in [("已验证", "通过"), ("未解决", "修改")]
            ],
            dict(total=1, missing={}, finished=2, batches=2, analyzed=["f"]),
        )
        self.assertEqual(result["quality"], "修改")
        self.assertEqual(result["conflicts"], ["k"])
        self.assertFalse(result["complete"])

    def test_pinned_context(self):
        patchtext = "@@ -3,2 +3,2 @@\n+    return helper()"
        source = (
            "class A:\n    def run(self):\n        return helper()\n"
            + "\n" * 60
            + "def helper():\n    return 2"
        )
        with patch.object(context.evidence, "content", return_value=source) as read:
            for _ in range(2):
                c = context.Context(
                    self.db, "a" * 40, self.root / "none", lambda s: True
                )
                text = c.get("file.py", patchtext)
                self.assertIn("class A", text)
                self.assertIn("def helper", text)
                self.assertEqual(c.get("../file.py", patchtext), "")
            read.assert_called_once_with("file.py", "a" * 40, None)
            c = context.Context(self.db, "b" * 40, self.root / "none", lambda s: True)
            c.get("file.py", patchtext)
            self.assertEqual(read.call_count, 2)

    def test_context_budget_and_remote_cap(self):
        with patch.object(
            context.evidence, "content", side_effect=RuntimeError("HTTP 404")
        ) as read:
            for allow in [False, True]:
                c = context.Context(
                    self.db, "a" * 40, self.root / "none", lambda s: allow
                )
                for i in range(10):
                    self.assertEqual(c.get(f"{i}.py", "@@ -1 +1 @@"), "")
                self.assertEqual(read.call_count, 2 if allow else 0)

    def test_alert_classification(self):
        m = {
            "口径": "2.5",
            "执行完成": [1, 1],
            "复核": [0, 1],
            "代码覆盖": [1, 1],
            "证据充分": [0, 1],
        }
        self.assertFalse(health.flags([m] * 3, [], v.h.START))
        self.assertIn("证据充分 0/1", health.activity([m]))
        m.update({"未启动批次": 2, "格式诊断": [1]})
        self.assertEqual(set(health.flags([m] * 2, [], v.h.START)), {"排队", "格式"})

    def test_full_context_and_invalidation(self):
        t = test_patrol.TestPatrol()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.step()
        t.summary()

        def api(path, payload=None):
            if "/files?" in path:
                return [
                    dict(filename="f.py", patch={"diff": "@@ -1 +1 @@\n-old\n+new"})
                ]
            return t.api(path, payload)

        with (
            patch.object(v.h, "api", side_effect=api),
            patch.object(context.evidence, "content", return_value="new"),
            patch.object(
                v, "ask", return_value={"质量": "通过", "完整": True, "依据": "覆盖"}
            ) as ask,
        ):
            self.assertEqual(t.step(11), v.READY)
            self.assertIn("f.py", ask.call_args.args[1][-1])
            t.note("新讨论")
            t.step(60)
            self.assertEqual(v.METRICS["重算原因"]["1"], ["讨论"])
            t.p["base"] = {"sha": "c" * 40}
            t.step(60)
            self.assertEqual(v.METRICS["重算原因"]["1"], ["基线"])

    def test_short_ids_roundtrip(self):
        ref = "a" * 40 + "/summary"
        reply = output(
            逐条整改=[dict(编号="R1", 状态="已验证", 证据="file:4")], 历史整改="已验证"
        )

        def invoke(cmd, **kwargs):
            schema = json.loads(Path(cmd[cmd.index("--output-schema") + 1]).read_text())
            self.assertEqual(
                schema["properties"]["逐条整改"]["items"]["properties"]["编号"]["enum"],
                ["R1"],
            )
            return cli(json.dumps(reply))

        with patch.object(v.subprocess, "run", side_effect=invoke):
            result = v.ask(engine.TASK, ["a", "B", "C", {ref: {"text": "问题"}}, []])
            self.assertEqual(result["逐条整改"][ref]["证据"], "file:4")

    def test_context_refuses_sensitive_material(self):
        c = context.Context(self.db, "a" * 40, self.root / "none", lambda s: True)
        with patch.object(
            context.evidence, "content", return_value="-----BEGIN PRIVATE KEY-----"
        ) as read:
            for name in [".env", "etc/app.key", "f.py"]:
                self.assertFalse(c.get(name, "@@ -1 +1 @@"))
            read.assert_called_once()

    def test_end_to_end_offline_retry_and_dashboard(self):
        original = v.ask
        t = test_patrol.TestPatrol()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.step()
        t.summary()
        t.clock.return_value += 11 * v.MINUTE
        data = output(必要证据=["缺实测"], 完整=False, 质量="修改")
        m = v.counters()
        with (
            patch.object(v, "METRICS", m),
            patch.object(v, "ask", original),
            patch.object(v, "scan", return_value="增量"),
            patch.object(
                v.subprocess,
                "run",
                side_effect=[cli("malformed"), cli(json.dumps(data))],
            ),
        ):
            errors = v.batch(t.db, v.h.hour_end(v.h.now()), lambda *a: None, metrics=m)
        self.assertFalse(errors)
        self.assertEqual(m["分析"], [1, 2])
        self.assertEqual(m["复核失败"], 0)
        self.assertEqual(m["执行完成"], [1, 1])
        self.assertEqual(m["代码覆盖"], [1, 1])
        self.assertEqual(m["证据充分"], [0, 1])
        self.assertEqual(m["合入建议"], 0)
        self.assertEqual(len(t.notes), 2)
        self.assertIn("即时恢复 1", health.activity([m]))
        self.assertIn("必要证据", test_patrol.g.view(t.db))
        self.assertNotIn("malformed", json.dumps(m))

    def test_no_technical_retry_after_defer(self):
        t = test_patrol.TestPatrol()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.step()
        t.summary()
        with patch.object(v, "DEADLINE", 0):
            for i in range(2):
                self.assertEqual(t.step(60), v.READ)
        a = v.read(t.db, "1")["versions"]["a" * 40]
        self.assertNotIn("failures", a)
        self.assertEqual(a["deferrals"], 2)
        self.assertEqual(t.step(60), v.READY)
        self.assertNotIn("deferrals", v.read(t.db, "1")["versions"]["a" * 40])
