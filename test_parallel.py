"""Offline checks for main-thread ownership, Git manifests and incremental analysis."""

import json
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import evidence
import patrol as v
import test_incremental as inc


class Parallel(unittest.TestCase):
    def setUp(self):
        self.real_ask = v.ask
        fixture = inc.Incremental()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.t = fixture.t
        self.db = self.t.db
        self.enterContext(patch.object(v, "BASE", self.t.root))
        self.enterContext(
            patch.object(v, "source_repo", return_value=self.t.root / "absent")
        )

    def prepare(self):
        self.t.clock.return_value += 11 * v.MINUTE
        for n in ("2", "3", "4"):
            self.db.execute(
                "insert into work select kind,?,created,data from work where num='1'",
                (n,),
            )
        self.db.commit()
        self.main = threading.get_ident()
        self.writers = []
        self.db.set_trace_callback(
            lambda sql: self.writers.append(threading.get_ident())
        )

        def api(path, payload=None):
            self.assertEqual(threading.get_ident(), self.main)
            self.assertIsNone(payload)
            if "/files?" in path:
                return [inc.file("first", "s" * 25000), inc.file("second", "d" * 25000)]
            if "/pulls/" in path:
                n = path.split("/")[-1]
                return dict(self.t.p, number=int(n), title="pr" + n)
            return self.t.api(path, payload)

        self.enterContext(patch.object(v.h, "api", side_effect=api))
        self.enterContext(patch.object(v, "scan", return_value="增量"))
        self.enterContext(patch.object(v, "DEADLINE", v.time.monotonic() + 1500))

    def run_batch(self, workers):
        m = v.counters()
        limit = v.DEADLINE
        with (
            patch.dict(v.OPTIONS, agent_workers=workers),
            patch.object(v, "METRICS", m),
        ):
            errors = v.batch(
                self.db, v.h.hour_end(v.h.now()), lambda *a: None, metrics=m
            )
        self.assertEqual(v.DEADLINE, limit)
        self.assertEqual(set(self.writers), {self.main})
        return m, errors

    def test_parallel_three_main_db(self):
        self.prepare()
        barrier = threading.Barrier(3, timeout=4)
        lock = threading.Lock()
        entered = set()
        active = set()

        def call(task, data, location):
            self.assertNotEqual(threading.get_ident(), self.main)
            key = data[1]
            with lock:
                self.assertNotIn(key, active)
                active.add(key)
                first = key not in entered
                entered.add(key)
                sync = first and len(entered) <= 3
            if sync:
                barrier.wait()
            with lock:
                active.remove(key)
            return dict(inc.OK, 依据=key)

        self.f.ask.side_effect = call
        m, errors = self.run_batch(3)
        self.assertEqual(errors, [])
        self.assertEqual(m["并发峰值"], 3)
        self.assertEqual(m["分析"], [8, 8])
        for n in ("1", "2", "3", "4"):
            d = v.read(self.db, n)
            self.assertEqual(d["versions"][d["sha"]]["summary"], "pr" + n)

    def test_failure_does_not_interrupt_other_prs(self):
        self.prepare()

        def call(task, data, location):
            if data[1] == "pr2":
                raise RuntimeError("HTTP 503")
            return inc.OK

        self.f.ask.side_effect = call
        m, errors = self.run_batch(2)
        self.assertEqual(len(errors), 1)
        self.assertEqual(m["并发峰值"], 2)
        self.assertEqual(m["执行完成"], [3, 4])
        self.assertEqual(v.read(self.db, "2")["status"], v.MANUAL)

    def test_single_slot(self):
        self.prepare()
        m, errors = self.run_batch(1)
        self.assertFalse(errors)
        self.assertEqual(m["并发峰值"], 1)

    def test_guarded_retry_without_gain(self):
        self.f.files = [inc.file("one.py")]
        self.f.ask.return_value = dict(inc.FIX, 完整=False, 上下文缺失=["上下文"])
        with patch.object(
            evidence, "content", side_effect=RuntimeError("HTTP 503")
        ) as fetch:
            for i in range(4):
                self.assertEqual(self.t.step(60), v.FIX)
        self.assertEqual(fetch.call_count, 3)
        self.f.ask.assert_called_once()
        self.assertFalse(self.f.version()["complete"])
        self.assertTrue(self.f.version()["coverage"]["context_exhausted"])

    def test_history_only_change_does_not_recompute_code(self):
        self.f.files = [inc.file(str(i), str(i) * 22000) for i in range(4)]
        self.t.step(11)
        self.assertEqual(self.f.ask.call_count, 4)

        def pending(task, data, location):
            return dict(
                inc.OK,
                历史整改="待核实",
                逐条整改={k: dict(状态="待核实", 证据="") for k in data[3]},
            )

        self.f.ask.side_effect = pending
        for i in ("0", "1"):
            d = v.read(self.db, "1")
            d.setdefault("retained", {})["item" + i] = dict(
                text="文件 " + i + " 边界", origin="c" * 40, comment=i
            )
            v.save(self.db, "1", d)
            self.assertEqual(self.t.step(60), v.MANUAL)
            self.assertEqual(list(self.f.ask.call_args.args[1][3]), ["item" + i])
        self.assertEqual(self.f.ask.call_count, 6)
        self.assertEqual(self.f.metrics["整改复用"], 1)

    def test_dedup_preserves_distinct_findings(self):
        item = dict(text="P1 越界", comment="summary", origin="a")
        d = dict(
            retained={
                "a": item,
                "b": dict(item, text="P1 越界。"),
                "c": dict(item, text="P1 泄漏"),
                "d": dict(item, origin="b"),
            }
        )
        self.assertEqual(list(v.blockers(d, None)), ["a", "c", "d"])

    def test_large_quota_new_calls_only(self):
        self.t.p["additions"] = 60000
        self.f.files = [inc.file(str(i), "s" * 22000) for i in range(5)]
        with patch.dict(v.OPTIONS, large_batches=2):
            for finished in (2, 4, 5):
                self.f.metrics.clear()
                self.f.metrics["分析"] = [0, 0]
                self.t.step(60)
                self.assertEqual(self.f.version()["coverage"]["finished"], finished)
                self.assertLessEqual(self.f.metrics["大单批次"]["1"], 2)
        self.assertEqual(self.f.ask.call_count, 5)

    def test_compare_limit_waits_for_material(self):
        self.f.files = [inc.file(str(i)) for i in range(101)]
        with patch.object(evidence, "confirm_paths", return_value=None) as compare:
            self.assertEqual(self.t.step(11), v.MANUAL)
            self.assertEqual(self.t.step(60), v.MANUAL)
            self.assertEqual(compare.call_count, 1)
            self.assertEqual(self.f.version()["fault"]["code"], "COMPARE_TRUNCATED")
            self.f.ask.assert_not_called()
            self.f.move()
            self.assertEqual(compare.call_count, 2)

    def test_worker_format_retry_and_deadline_isolation(self):
        # Exercise the actual CLI wrapper with per-thread fake responses.
        real_ask = self.real_ask
        self.prepare()
        barrier = threading.Barrier(3, timeout=5)
        first = set()
        seen = {}
        lock = threading.Lock()

        def invoke(cmd, **kw):
            title = next(
                "pr" + str(i)
                for i in range(1, 5)
                if '"pr' + str(i) + '"' in kw["input"]
            )
            with lock:
                sync = title not in first and len(first) < 3
                first.add(title)
                seen[title] = seen.get(title, 0) + 1
            if sync:
                barrier.wait()
            self.assertLessEqual(kw["timeout"], 240)
            parsed = dict(
                inc.OK,
                历史整改="无",
                逐条整改=[],
                必要证据=[],
                建议材料=[],
                上下文缺失=[],
            )
            text = "bad" if title == "pr2" and seen[title] == 1 else json.dumps(parsed)
            return subprocess.CompletedProcess(cmd, 0, stdout=text)

        with (
            patch.object(v, "ask", real_ask),
            patch.object(v.subprocess, "run", side_effect=invoke),
        ):
            m, errors = self.run_batch(3)
        self.assertFalse(errors)
        self.assertEqual(m["分析"], [8, 9])
        self.assertEqual(m["分析格式失败"], 1)
        self.assertEqual(len(m["格式恢复"]), 1)
        self.assertEqual(set(m["PR分析秒"]), set("1234"))

    def test_interleaved_deadlines(self):
        before = v.DEADLINE
        seen = {}
        barrier = threading.Barrier(2, timeout=4)

        def steps(n, limit):
            try:
                v.DEADLINE = limit
                yield v.engine.TASK, [n], n
                self.assertEqual(v.DEADLINE, limit)
            finally:
                v.DEADLINE = before

        def fake(task, data, location):
            barrier.wait()
            seen[location] = v.remaining()
            return inc.OK

        self.f.ask.side_effect = fake
        start = v.time.monotonic()
        v.schedule(
            [(str(i), steps(str(i), start + i * 100)) for i in [1, 2]],
            self.f.metrics,
            2,
        )
        self.assertIs(v.DEADLINE, before)
        self.assertAlmostEqual(seen["2"] - seen["1"], 100, delta=2)

    def test_capability_recovered_on_local_object_arrival(self):
        self.f.files = [inc.file(str(i)) for i in range(101)]
        with patch.object(
            evidence, "confirm_paths", side_effect=[None, True]
        ) as verify:
            self.assertEqual(self.t.step(11), v.MANUAL)
            with patch.object(evidence, "has_commits", return_value=True):
                self.assertEqual(self.t.step(60), v.READY)
            self.assertEqual(verify.call_count, 2)
            self.assertFalse(self.f.version().get("fault"))
            self.assertEqual(len(self.t.notes), 2)

    def test_history_incomplete_never_approves(self):
        self.f.files = [inc.file("large", "x" * 65000)]
        self.t.step(11)
        d = v.read(self.db, "1")
        d["retained"] = {"item": dict(text="P1 待核实", comment="summary", origin="e")}
        v.save(self.db, "1", d)
        self.assertEqual(self.t.step(60), v.MANUAL)
        self.assertEqual(self.f.version()["coverage"]["history_unmapped"], 1)

    def test_legacy_signature_keeps_exact_progress(self):
        self.f.files = [inc.file("a", "x" * 25000), inc.file("b", "y" * 25000)]
        d = v.read(self.db, "1")
        old = {"item": dict(text="P1 待核实", comment="summary", origin="e")}
        d["retained"] = old
        v.save(self.db, "1", d)
        original = v.fingerprint

        def legacy(x):
            if isinstance(x, list) and x and x[0] == "inputs-1":
                x = x.copy()
                x[6] = x[6].copy()
                x[6][3] = old
            return original(x)

        self.f.ask.side_effect = [inc.OK, v.ContinueNextHour()]
        with patch.object(v, "fingerprint", side_effect=legacy):
            self.assertEqual(self.t.step(11), v.READ)
        self.f.ask.side_effect = None
        self.f.ask.reset_mock()
        self.t.step(60)
        self.assertEqual(self.f.ask.call_count, 2)
        self.assertIn("item", self.f.ask.call_args.args[1][3])

    def test_manual_priority_survives_other_batch_and_report_refresh(self):
        self.f.files = [inc.file("a.c", "x" * 20000), inc.file("b.c", "y" * 20000)]

        def call(task, data, location):
            old = data[3]
            if not changed:
                if data[4][0][0] == "a.c":
                    return dict(inc.FIX, 依据="P2 a.c:1 泄漏")
                return dict(质量="人工", 依据="P1 b.c:1 并发风险", 完整=False)
            risk = any("b.c" in x["text"] for x in old.values())
            status = "待核实" if risk else "已验证"
            return dict(
                inc.OK,
                历史整改=status if old else "无",
                逐条整改={
                    k: dict(状态=status, 证据="" if risk else "a.c:1 已核实")
                    for k in old
                },
            )

        changed = False
        self.f.ask.side_effect = call
        self.assertEqual(self.t.step(11), v.FIX)
        changed = True
        note = self.t.notes[-1]
        note["body"] = note["body"].replace("综合", "综合评分")
        self.assertEqual(self.t.step(60), v.MANUAL)
        fixes = self.f.version()["fixes"]
        self.assertEqual(
            {x["text"]: x["status"] for x in fixes.values()},
            {"P2 a.c:1 泄漏": "已验证", "P1 b.c:1 并发风险": "待核实"},
        )

    def test_legacy_partial_archive(self):
        rev = dict(
            quality="修改", blocking_summaries=["P2 a"], summary="P2 a / P1 b / P3 c"
        )
        items = v.blockers(dict(versions={"old": rev}), None, archive=True)
        self.assertEqual([i["text"] for i in items.values()], ["P2 a", "P1 b"])

    def test_mixed_history_item_cache(self):
        self.t.step(11)

        def call(task, data, location):
            entries = {
                k: dict(状态="已验证", 证据="one:1 已修复")
                if k == "a"
                else dict(状态="未解决", 证据="one:2 仍存在")
                for k in data[3]
            }
            return dict(inc.FIX, 历史整改="未解决", 逐条整改=entries)

        self.f.ask.side_effect = call
        for keys in ("ab", "abc"):
            d = v.read(self.db, "1")
            d["retained"] = {
                k: dict(text="one 问题 " + k, origin="e", comment=k) for k in keys
            }
            v.save(self.db, "1", d)
            self.assertEqual(self.t.step(60), v.FIX)
            fixes = self.f.version()["fixes"]
            self.assertEqual(fixes["a"]["status"], "已验证")
            self.assertEqual(fixes["b"]["status"], "未解决")
            self.assertEqual(fixes["a"]["proof"], ["one:1 已修复"])
        self.assertEqual(self.f.metrics["整改复用"], 2)
        self.assertEqual(list(self.f.ask.call_args.args[1][3]), ["c"])

    def test_unexplained_group_veto_blocks_approval(self):
        group = {"a": dict(text="P1")}
        result = dict(
            inc.OK, 历史整改="已验证", 逐条整改={"a": dict(状态="已验证", 证据="one:2")}
        )
        for change in [
            dict(质量="修改"),
            dict(完整=False),
            dict(历史整改="未解决"),
            dict(必要证据=["test"]),
        ]:
            checks, cacheable = v.history_checks(group, {**result, **change}, "sha")
            self.assertFalse(cacheable)
            item = checks["a"]
            self.assertNotEqual(item["status"], "已验证")

    def test_merge_and_trees_arrive_after_tips(self):
        self.f.files = [inc.file(str(i)) for i in range(101)]
        merge = "d" * 40

        def git_read(repo, *args):
            if args[0] == "cat-file":
                if args[-1] == merge and stage == 0:
                    raise OSError("missing commit")
                return b"commit\n"
            if args[0] == "rev-parse":
                return b"true\n"
            if args[0] == "diff":
                if stage == 1:
                    raise OSError("missing tree")
                return b"".join(b"A\0" + str(i).encode() + b"\0" for i in range(101))
            raise AssertionError(args)

        api = v.h.api
        compares = []

        def get(path, payload=None):
            if "/compare/" in path:
                compares.append(path)
                return dict(truncated=True, merge_base_commit={"sha": merge})
            return api(path, payload)

        with (
            patch.object(v, "source_repo", return_value=self.t.root),
            patch.object(evidence, "git_read", side_effect=git_read),
            patch.object(v.h, "api", side_effect=get),
        ):
            stage = 0
            self.assertEqual(self.t.step(11), v.MANUAL)
            for stage in (0, 1):
                self.assertEqual(self.t.step(60), v.MANUAL)
                self.assertEqual(self.f.version()["failures"], 1)
                self.assertNotIn("git_probe", self.f.version())
                self.assertEqual(len(compares), 1)
            stage = 2
            self.assertEqual(self.t.step(60), v.READY)
            self.assertEqual(len(compares), 2)
            self.assertNotIn("fault", self.f.version())

    def test_spare_admission_checks_budget_after_slot_frees(self):
        self.prepare()
        now = [1000]
        calls = {}

        def ask(task, data, location):
            key = data[1]
            calls[key] = calls.get(key, 0) + 1
            if calls[key] == 2:
                raise v.ContinueNextHour()
            if calls[key] == 3:
                now[0] += 130
            return inc.OK

        self.f.ask.side_effect = ask
        with (
            patch.object(v, "DEADLINE", 1600),
            patch.object(v.time, "monotonic", side_effect=lambda: now[0]),
        ):
            m, errors = self.run_batch(1)
        self.assertFalse(errors)
        self.assertEqual(len(m["追加续检"]), 1)
        for n in "1234":
            d = v.read(self.db, n)
            self.assertEqual(
                "last_extra" in d["versions"][d["sha"]], n in m["追加续检"]
            )
        self.assertFalse(v.EXTRA)


class GitProof(unittest.TestCase):
    def test_local_rename_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-C",
                        tmp,
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@localhost",
                        "-c",
                        "commit.gpgsign=false",
                        *args,
                    ],
                    text=True,
                ).strip()

            git("init", "-q")
            (repo / "old").write_text("data")
            git("add", "old")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("mv", "old", "new")
            git("commit", "-qm", "move")
            head = git("rev-parse", "HEAD")
            self.assertTrue(evidence.git_paths(repo, base, head, base, {"new": "old"}))
            self.assertFalse(evidence.git_paths(repo, base, head, base, {"new": None}))
            self.assertFalse(evidence.git_paths(repo, base, head, head, {"new": "old"}))
            self.assertIsNone(
                evidence.git_paths(repo, base, "d" * 40, base, {"new": "old"})
            )
            p = dict(base=dict(sha=base), head=dict(sha=head))
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            with patch.object(
                v.h,
                "api",
                return_value=dict(truncated=True, merge_base_commit=dict(sha=base)),
            ):
                self.assertTrue(
                    evidence.confirm_paths(p, {"new"}, v.budget, [repo], {"new": "old"})
                )
