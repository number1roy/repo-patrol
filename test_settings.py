import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import settings
import hourly
from install_local import specs


class ConfigTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def project(self, name, repo, write="false"):
        path = self.root / (name + ".toml")
        path.write_text(
            f'repository="{repo}"\naccount="tester"\nbot="robot"\nstart="2026-12-01T00:00:00+08:00"\nstate_dir="{self.root}/db"\noutput_dir="{self.root}/out"\nwrite={write}\n'
        )
        return path

    def test_different_projects(self):
        a, b = [
            settings.load(self.project(k, repo))
            for k, repo in [("a", "team-a/tool"), ("b", "team-b/tool")]
        ]
        self.assertNotEqual(a["state_dir"], b["state_dir"])
        self.assertNotEqual(a["output_dir"], b["output_dir"])

    def test_project_review_focus(self):
        for name in ("Alpha", "Beta"):
            config = self.project(name, "team/" + name)
            with config.open("a") as f:
                f.write(f'focus = "{name} review"\n')
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "import patrol; print(patrol.engine.TASK)",
                ],
                cwd=Path(__file__).resolve().parent,
                env={**os.environ, "PATROL_CONFIG": str(config)},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn(name + " review", result.stdout)

    def test_safe_paths(self):
        for repo in [
            "org/..",
            "../repo",
            "/abs",
            "one/project/subdir",
            "org/name?",
            "name",
        ]:
            with self.assertRaises(ValueError):
                settings.load(self.project("bad", repo))

    def test_labels(self):
        a, b = [
            list(specs(self.project(k, repo)))
            for k, repo in [("a", "one-two/three"), ("b", "one/two-three")]
        ]
        self.assertNotEqual(a[0]["Label"], b[0]["Label"])
        self.assertIn("--read-only", a[0]["ProgramArguments"])
        self.assertEqual(a[1]["StartCalendarInterval"], {"Hour": 17, "Minute": 0})
        for spec in a + b:
            self.assertEqual(spec, plistlib.loads(plistlib.dumps(spec)))

    def test_write_opt_in(self):
        spec = next(specs(self.project("demo", "team/project", "true")))
        self.assertNotIn("--read-only", spec["ProgramArguments"])
        self.assertEqual(set(spec["EnvironmentVariables"]), {"PATROL_CONFIG", "PATH"})

    def test_no_config(self):
        with patch.object(settings, "CONFIG", None), self.assertRaises(RuntimeError):
            settings.require_config()

    def test_block_write(self):
        with (
            patch.object(settings, "CONFIG", "config"),
            patch.object(settings, "CFG", {"write": False}),
            patch.object(subprocess, "run") as run,
        ):
            with self.assertRaises(RuntimeError):
                hourly.api("repos/a/b/issues/1/comments", {"body": "test"})
            run.assert_not_called()

    def test_two_report_sets(self):
        for key, repo in [("a", "red/tool"), ("b", "blue/tool")]:
            config = self.project(key, repo)
            env = {**os.environ, "PATROL_CONFIG": str(config)}
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(Path(__file__).with_name("digest.py")),
                    "--preview",
                ],
                env=env,
                capture_output=True,
                check=True,
            )
            out = self.root / "out" / repo
            self.assertTrue((self.root / "db" / repo / "work.sqlite3").exists())
            self.assertIn(repo, (out / "index.html").read_text())
            self.assertIn(repo, next(out.glob("daily-*.html")).read_text())
            self.assertTrue(next(out.glob("weekly-*.eml")).is_file())

    def test_project_skip_isolation(self):
        a = self.project("one", "red/tool")
        b = self.project("two", "blue/tool")

        def run(config, script, *args, check=True):
            return subprocess.run(
                [sys.executable, "-B", str(Path(__file__).with_name(script)), *args],
                env={**os.environ, "PATROL_CONFIG": str(config)},
                capture_output=True,
                text=True,
                check=check,
            )

        for config in (a, b):
            run(config, "digest.py", "--preview")
        dest = str(self.root / "skip.json")
        run(a, "skip_pr.py", "add", "42", "--reason", "duplicate")
        run(a, "skip_pr.py", "export", dest)
        self.assertIn("#42", run(a, "skip_pr.py", "list").stdout)
        self.assertNotIn("#42", run(b, "skip_pr.py", "list").stdout)
        self.assertNotEqual(
            run(b, "skip_pr.py", "import", dest, check=False).returncode, 0
        )
        self.assertNotIn("#42", run(b, "skip_pr.py", "list").stdout)
        self.assertIn("duplicate", (self.root / "out/red/tool/index.html").read_text())
