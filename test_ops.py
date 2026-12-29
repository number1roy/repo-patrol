"""Portable recovery drills. Never access the user's real jobs or credentials."""

import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import install_local as install
import ops

ROOT = Path(__file__).resolve().parent


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="test patrol "))
        )
        self.src = self.project("old")
        self.dst = self.project("new")
        self.copy = self.tmp / "snapshot"
        self.invoke(self.src, "deploy", "--local")
        self.db = self.tmp / "old/state/org/repo/work.sqlite3"
        self.target = self.tmp / "new/state/org/repo/work.sqlite3"
        self.out = self.tmp / "old/out/org/repo"
        self.log = self.out / "2026-12-29_10-00-00.md"
        self.log.write_text("记录")
        with self.connect(self.db) as db:
            db.execute("insert into patrol_meta values('excluded_pulls','[\"8\"]')")
            for n in ("7", "8", "9"):
                rev = dict(
                    failures=2,
                    failure="分析超时",
                    execution="失败",
                    attempts=[{"id": 42, "at": "2026-12-28T14:00:00+08:00"}],
                    retry_after="2026-12-28T15:00:00+08:00",
                    coverage=dict(
                        size="小",
                        total=4,
                        read=4,
                        analyzed=[],
                        restored=[],
                        missing={},
                        finished=3,
                        batches=4,
                    ),
                )
                data = dict(
                    sha="abc",
                    status=ops.v.MANUAL if n != "9" else ops.v.FIX,
                    versions={"abc": rev},
                )
                db.execute(
                    "insert into work values('pulls',?,?,?)",
                    (n, "2026-12-28T12:00:00+08:00", json.dumps(data)),
                )

    def project(self, name, repo="org/repo", write="false"):
        p = self.tmp / (name + ".toml")
        p.write_text(
            f'repository="{repo}"\naccount="demo"\nbot="robot"\nstart="2026-12-20T00:00:00+08:00"\nwrite={write}\nstate_dir="{self.tmp / name}/state"\noutput_dir="{self.tmp / name}/out"\n'
        )
        return p

    def connect(self, p):
        db = sqlite3.connect(p)
        self.addCleanup(db.close)
        return db

    def invoke(self, project, *args, fail=False):
        r = subprocess.run(
            [sys.executable, "-B", str(ROOT / "ops.py"), *args],
            env=dict(os.environ, PATROL_CONFIG=str(project)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bool(r.returncode), fail, r.stderr)
        return r.stdout + r.stderr

    def test_roundtrip_and_redeploy(self):
        self.invoke(self.src, "backup", self.copy)
        self.invoke(self.dst, "deploy", "--local", "--backup", self.copy)
        self.invoke(self.dst, "deploy", "--local")
        self.assertEqual(ops.v.excluded_pulls(self.connect(self.target)), {"8"})
        out = self.tmp / "new/out/org/repo"
        self.assertEqual((out / self.log.name).read_text(), "记录")
        self.assertIn("org/repo", (out / "index.html").read_text())
        self.assertIn("SQLite 正常", self.invoke(self.dst, "doctor", "--offline"))
        self.assertIn(
            "禁止覆盖",
            self.invoke(
                self.dst, "deploy", "--local", "--backup", self.copy, fail=True
            ),
        )
        self.assertIn("尚不存在", self.invoke(self.src, "backup", self.copy, fail=True))
        self.assertEqual(
            {p.name for p in self.copy.iterdir()},
            {self.log.name, "manifest.json", "work.sqlite3"},
        )

    def test_failed_import_cleans_up(self):
        self.invoke(self.src, "backup", self.copy)
        for name in [self.log.name, "work.sqlite3"]:
            path = self.copy / name
            raw = path.read_bytes()
            path.write_bytes(b"bad")
            self.assertIn(
                "校验失败",
                self.invoke(
                    self.dst, "deploy", "--local", "--backup", self.copy, fail=True
                ),
            )
            self.assertFalse(self.target.exists())
            self.assertFalse((self.tmp / "new/out/org/repo" / self.log.name).exists())
            path.write_bytes(raw)

    def test_identity_and_path_checks(self):
        self.invoke(self.src, "backup", self.copy)
        self.assertIn(
            "不匹配",
            self.invoke(
                self.project("other", "other/repo"),
                "deploy",
                "--local",
                "--backup",
                self.copy,
                fail=True,
            ),
        )
        p = self.copy / "manifest.json"
        data = json.loads(p.read_text())
        data["files"]["../unsafe"] = "bad"
        p.write_text(json.dumps(data))
        self.assertIn(
            "非法",
            self.invoke(
                self.dst, "deploy", "--local", "--backup", self.copy, fail=True
            ),
        )
        self.assertFalse(self.target.exists())

    def test_lock(self):
        with ops.locks.acquire(self.db.parent / "lock"):
            self.assertIn("Busy", self.invoke(self.src, "backup", self.copy, fail=True))
            self.assertFalse(self.copy.exists())

    def test_retry_is_scoped_and_transactional(self):
        self.assertIn("#7", self.invoke(self.src, "retry"))
        self.invoke(self.src, "retry", "--apply", fail=True)
        for n in ["8", "9", "123"]:
            self.invoke(self.src, "retry", "7", n, "--apply", fail=True)
        db = self.connect(self.db)
        self.assertEqual(ops.v.read(db, "7")["versions"]["abc"]["failures"], 2)
        self.invoke(self.src, "retry", "7", "--apply")
        a = ops.v.read(db, "7")["versions"]["abc"]
        self.assertEqual(
            (a["failures"], a["coverage"]["finished"], a["attempts"][0]["id"]),
            (1, 3, 42),
        )
        self.assertNotIn("retry_after", a)
        self.invoke(self.src, "retry", "7", "--apply", fail=True)

    def test_offline_cannot_write(self):
        self.invoke(self.dst, "deploy", "--local", "--write", fail=True)
        self.invoke(self.dst, "deploy", "--write", fail=True)
        self.assertFalse(self.target.exists())

    def test_shortcut(self):
        result = subprocess.run(
            ["bash", str(ROOT / "Manage-Skips.command")],
            env=dict(
                os.environ, PATROL_PYTHON=sys.executable, PATROL_CONFIG=str(self.src)
            ),
            text=True,
            input="\n",
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("#8", result.stdout)

    def test_doctor_refuses_wrong_login(self):
        with (
            patch.object(ops.shutil, "which", return_value="/tool"),
            patch.object(
                ops.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, b"--output-schema", b""
                ),
            ),
            patch.object(ops.h, "api", return_value={"login": "other"}) as api,
            patch.object(ops.h, "DB", self.tmp / "empty"),
        ):
            with self.assertRaisesRegex(ValueError, "账号"):
                ops.doctor(True)
            api.assert_called_once_with("user")

    def test_loaded_jobs_and_rollback(self):
        project = self.project("write", write="true")
        jobs = list(install.specs(project))
        folder = self.tmp / "Library/LaunchAgents"
        loaded = {}

        def launch(action, key, *args, **kwargs):
            if action == "bootstrap":
                p = Path(args[0])
                job = plistlib.loads(p.read_bytes())
                if (
                    job["Label"].endswith(".digest")
                    and failing
                    and b"replaced" not in p.read_bytes()
                ):
                    raise RuntimeError("bootstrap error")
                loaded[job["Label"]] = p
            elif action == "bootout":
                loaded.pop(key.split("/")[-1])
            else:
                p = loaded.get(key.split("/")[-1])
                if p:
                    return f"path = {p}\n"

        with (
            patch.object(install, "launch", side_effect=launch),
            patch.object(Path, "home", return_value=self.tmp),
            patch.object(install.settings, "CONFIG", str(project)),
            patch.object(install.settings, "CFG", {"write": True}),
        ):
            failing = False
            install.activate(project)
            self.assertEqual(len(loaded), 2)
            hourly = loaded[jobs[0]["Label"]]
            self.assertIn(
                "--read-only", plistlib.loads(hourly.read_bytes())["ProgramArguments"]
            )
            install.activate(project, True)
            self.assertNotIn(
                "--read-only", plistlib.loads(hourly.read_bytes())["ProgramArguments"]
            )
            old = {}
            for path in folder.glob("*.plist"):
                path.write_bytes(
                    plistlib.dumps(
                        dict(plistlib.loads(path.read_bytes()), replaced=True)
                    )
                )
                old[path] = path.read_bytes()
            failing = True
            with self.assertRaisesRegex(RuntimeError, "bootstrap error"):
                install.activate(project)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(old, {p: p.read_bytes() for p in folder.glob("*.plist")})

    def test_deploy_rolls_back_import_and_dashboard(self):
        from argparse import Namespace

        self.invoke(self.src, "backup", self.copy)
        out = self.tmp / "empty"
        out.mkdir()
        db = out / "work.sqlite3"
        board = out / "index.html"
        board.write_text("old")
        with (
            patch.object(ops.sys, "platform", "darwin"),
            patch.object(ops.cfg, "CONFIG", str(self.dst)),
            patch.object(ops.cfg, "REPO", "org/repo"),
            patch.object(ops.h, "USER", "demo"),
            patch.object(ops.h, "BOT", "robot"),
            patch.object(ops.h, "DB", db),
            patch.object(ops.v, "OUT", out),
            patch.object(ops.digest, "OUT", out),
            patch.object(ops, "doctor"),
            patch.object(
                install, "activate", side_effect=RuntimeError("launch failed")
            ),
            self.assertRaisesRegex(RuntimeError, "launch failed"),
        ):
            ops.deploy(Namespace(local=False, write=False, backup=self.copy))
        self.assertEqual(list(out.iterdir()), [board])
        self.assertEqual(board.read_text(), "old")

    def test_online_doctor_reads_only(self):
        with (
            patch.object(ops.shutil, "which", return_value="/tool"),
            patch.object(
                ops.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, b"--output-schema", b""
                ),
            ),
            patch.object(
                ops.h,
                "api",
                side_effect=[
                    {"login": ops.h.USER},
                    {"full_name": ops.cfg.REPO, "permissions": {"pull": True}},
                ],
            ) as api,
            patch.object(ops.h, "DB", self.db),
        ):
            ops.doctor(True)
            self.assertEqual(
                [c.args for c in api.call_args_list], [("user",), (ops.h.ROOT,)]
            )

    def test_reject_foreign_job(self):
        folder = self.tmp / "Library/LaunchAgents"
        folder.mkdir(parents=True)
        job = next(install.specs(self.src))
        path = folder / (job["Label"] + ".plist")
        job["EnvironmentVariables"]["PATROL_CONFIG"] = str(self.dst)
        path.write_bytes(plistlib.dumps(job))
        with (
            patch.object(install, "launch", return_value=None) as run,
            patch.object(Path, "home", return_value=self.tmp),
            patch.object(install.settings, "CONFIG", str(self.src)),
            self.assertRaisesRegex(ValueError, "其他配置"),
        ):
            install.activate(self.src)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(plistlib.loads(path.read_bytes()), job)

    def test_requeue_discards_only_current_bad_pages(self):
        db = self.connect(self.db)
        data = ops.v.read(db, "7")
        data["versions"]["abc"].update(failure="差异核对失败", signature="target")
        ops.v.save(db, "7", data)
        with db:
            db.execute(
                "create table pending_pages(num text,sig text,page integer,body text)"
            )
            db.executemany(
                "insert into pending_pages values(?,?,1,'[]')",
                [("7", "target"), ("8", "target"), ("7", "other")],
            )
        self.invoke(self.src, "retry", "7", "--apply")
        self.assertEqual(
            set(db.execute("select num,sig from pending_pages")),
            {("8", "target"), ("7", "other")},
        )
