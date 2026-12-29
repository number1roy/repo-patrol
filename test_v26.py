import subprocess
import unittest
from unittest.mock import patch

import patrol as v
import review_context as context
import review_engine as engine
import test_patrol

DIFF = "@@ -11 +11 @@\n-workers=3\n+workers=5\n"
GOOD = dict(质量="通过", 完整=True, 依据="已核实")
GAP = dict(GOOD, 完整=False, 上下文缺失=["缺少上下文"])


class V26(unittest.TestCase):
    def setUp(self):
        self.ask = v.ask
        t = self.t = test_patrol.TestPatrol()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.enterContext(
            patch.object(v, "source_repo", return_value=t.root / "absent")
        )
        self.enterContext(patch.object(v, "DEADLINE", None))
        self.metrics = {"分析": [0, 0]}
        self.enterContext(patch.object(v, "METRICS", self.metrics))
        t.step()
        t.summary()

    def current(self):
        return v.read(self.t.db, "1")["versions"]["a" * 40]

    def files(self, files):
        def load(*args):
            return files, dict(
                total=len(files), read=len(files), restored=[], missing={}
            )

        self.enterContext(patch.object(v, "files_for", side_effect=load))

    def test_secret_never_added(self):
        db = self.t.db
        db.execute("insert into analysis_cache values('上下文/old','FAKE_FOR_TEST')")
        db.execute("insert into analysis_cache values('other','keep')")
        v.init(db)
        self.files({"config.ini": DIFF, "f.py": DIFF, ".env.py": DIFF})
        with (
            patch.object(
                context.evidence,
                "content",
                return_value="api_token=FAKE_FOR_TEST\n"
                + "# filler\n" * 9
                + "workers=5",
            ) as read,
            patch.object(v, "ask", return_value=GOOD) as ask,
        ):
            self.t.step(11)
            self.assertNotIn("FAKE_FOR_TEST", str(ask.call_args))
            self.assertEqual(read.call_count, 1)
        self.assertEqual(
            db.execute(
                "select count(*) from analysis_cache where v like '%FAKE_FOR_TEST%'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            db.execute("select v from analysis_cache where k='other'").fetchone()[0],
            "keep",
        )
        for text in [
            '"password": "test"',
            "API_KEY = 'x'",
            "Authorization: Bearer 123456",
            "client_secret='x'",
            "-----BEGIN RSA PRIVATE KEY-----",
        ]:
            self.assertRegex(text, context.SENSITIVE)

    def test_retry_only_missing_batch(self):
        self.files({"a.py": DIFF + " " + ("x" * 35962) + "\n", "b.py": DIFF})
        with (
            patch.object(
                context.evidence,
                "content",
                side_effect=["a\n" * 20, RuntimeError("HTTP 503"), "b\n" * 20],
            ) as read,
            patch.object(v, "ask", side_effect=[GOOD, GAP, GOOD]) as ask,
        ):
            self.t.step(11)
            self.assertIn("context_retry_at", self.current()["coverage"])
            self.assertIn("上下文待重试", test_patrol.g.view(self.t.db))
            self.t.step(59)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(self.t.step(1), v.READY)
            self.assertEqual(read.call_count, 3)
            self.assertEqual(ask.call_count, 3)
            self.assertEqual(list(ask.call_args.args[1][-1]), ["b.py"])
            self.assertFalse(self.current()["coverage"]["context_pending"])

    def test_cap_and_reuse_unchanged_input(self):
        self.files({"f.py": DIFF})
        with (
            patch.object(
                context.evidence, "content", side_effect=RuntimeError("HTTP 503")
            ) as read,
            patch.object(v, "ask", return_value=GAP) as ask,
        ):
            for _ in range(5):
                self.t.step(60)
            self.assertEqual(read.call_count, 3)
            self.assertEqual(ask.call_count, 1)
            self.assertEqual(
                self.current()["coverage"]["context_exhausted"], {"f.py": "临时失败"}
            )
            self.assertFalse(self.current()["complete"])

    def test_permanent_missing(self):
        self.files({"f.py": DIFF})
        with (
            patch.object(
                context.evidence, "content", side_effect=RuntimeError("HTTP 404")
            ) as read,
            patch.object(v, "ask", return_value=GAP),
        ):
            self.t.step(11)
            self.t.step(120)
            self.assertEqual(read.call_count, 1)
            self.assertNotIn("context_retry_at", self.current()["coverage"])

    def test_budget_skip(self):
        c = context.Context(self.t.db, "a" * 40, self.t.root / "none", lambda _: False)
        self.assertFalse(c.get("f.py", DIFF))
        self.assertEqual(c.pending, {"f.py": "预算不足"})

    def test_split_and_cached_ranges(self):
        ids = [1, 100, 200, 300, 500]
        source = "\n".join("x" * 9050 if i in ids else "src" for i in range(1, 590))
        files = {
            "demo.cpp": "".join(
                f"@@ -{i} +{i} @@\n-old\n+" + "x" * 9050 + "\n" for i in ids
            )
        }
        groups = list(v.chunks(files.items()))
        with patch.object(context.evidence, "content", return_value=source) as read:
            for _ in range(2):
                c = context.Context(
                    self.t.db, "a" * 40, self.t.root / "none", lambda _: True
                )
                a, b = [c.batch(g, files)["demo.cpp"] for g in groups]
                self.assertIn("1: xxx", a)
                self.assertIn("500: xxx", b)
                self.assertFalse(b.startswith("1:"))
            read.assert_called_once()
        diff = "@@ -1 +1,500 @@\n" + "+abc\n" * 500
        self.assertEqual(context.positions(diff, len(diff) - 99, 99), [481])

    def test_timeout_budget(self):
        self.t.p["additions"] = 51000
        with (
            patch.object(v, "ask", self.ask),
            patch.object(v, "DEADLINE", v.time.monotonic() + 1000),
            patch.object(v, "LARGE_REMAINING", 120),
            patch.object(
                v.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 110)
            ),
        ):
            self.assertEqual(self.t.step(11), v.READ)
        self.assertEqual(self.metrics["分析"], [0, 0])
        self.assertEqual(
            set(v.health.flags([self.metrics] * 3, [], v.h.START)), {"预算"}
        )

    def test_full_timeout(self):
        with (
            patch.object(v, "ask", self.ask),
            patch.object(
                v.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 240)
            ),
        ):
            self.t.step(11)
        self.assertEqual(self.metrics["分析"], [0, 1])
        self.assertIn("分析", v.health.flags([self.metrics] * 3, [], v.h.START))
        self.metrics.update(分析格式失败=1, 格式诊断=[1])
        self.assertEqual(
            set(v.health.flags([self.metrics] * 3, [], v.h.START)), {"格式"}
        )

    def test_distinct_evidence(self):
        texts = [
            "测试 a b.py",
            "测试 ab.py",
            "验证 --mode a b",
            "验证 --mode ab",
            "验证 `a  b`",
            "验证 `a b`",
        ]
        r = engine.combine(
            dict(gaps=[]), [dict(GOOD, 必要证据=[x]) for x in texts], dict(total=0)
        )
        self.assertEqual(r["materials"]["必要证据"], texts)

    def test_progress_still_earns_extension(self):
        self.files({"a.cpp": "x" * 85000})
        with patch.object(
            v,
            "ask",
            side_effect=[GOOD, v.ContinueNextHour, GOOD, v.ContinueNextHour, GOOD],
        ):
            for n in [1, 2]:
                self.assertEqual(self.t.step(60), v.READ)
                current = self.current()
                self.assertEqual(current["deferrals"], n)
                self.assertEqual(current["stalled"], 0)
            with (
                patch.object(v, "DEADLINE", 5000),
                patch.object(v.time, "monotonic", return_value=1000),
            ):
                with v.analysis_window(self.t.p, current):
                    self.assertEqual(v.DEADLINE, 1480)
            self.assertEqual(self.t.step(60), v.READY)
            self.assertNotIn("deferrals", self.current())
            self.assertNotIn("stalled", self.current())

    def test_no_context_retry_for_missing_test_results(self):
        self.files({"f.py": DIFF})
        with (
            patch.object(
                context.evidence, "content", side_effect=RuntimeError("HTTP 503")
            ) as read,
            patch.object(
                v, "ask", return_value=dict(GOOD, 完整=False, 必要证据=["缺实测"])
            ),
        ):
            self.t.step(11)
            self.t.step(120)
            self.assertEqual(read.call_count, 1)
            self.assertNotIn("context_retry_at", self.current()["coverage"])

    def test_retry_timeout_after_format_failure(self):
        self.t.p["additions"] = 51000
        with (
            patch.object(v, "ask", self.ask),
            patch.object(v, "DEADLINE", v.time.monotonic() + 1000),
            patch.object(v, "LARGE_REMAINING", 120),
            patch.object(
                v.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout="bad"),
                    subprocess.TimeoutExpired("codex", 110),
                ],
            ),
        ):
            self.assertEqual(self.t.step(11), v.READ)
        self.assertEqual(self.metrics["分析"], [0, 1])
        self.assertEqual(self.metrics["分析格式失败"], 1)
        self.assertEqual(
            set(v.health.flags([self.metrics] * 3, [], v.h.START)), {"预算", "格式"}
        )

    def test_changed_material_resets_wait(self):
        with patch.object(v, "DEADLINE", 0):
            self.t.step(60)
            self.t.step(60)
            self.assertEqual(self.current()["stalled"], 2)
            self.t.note("新讨论")
            self.t.step(60)
            self.assertEqual(self.current()["deferrals"], 1)
            self.assertEqual(self.current()["stalled"], 1)
