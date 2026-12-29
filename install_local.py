"""Generate project-specific macOS LaunchAgents. Load jobs only on explicit deployment."""

import argparse
from contextlib import ExitStack
import subprocess
import tempfile
import hashlib
import os
from pathlib import Path
import plistlib
import sys
import settings


def specs(config):
    config = Path(config).expanduser().resolve(strict=True)
    project = settings.load(config)
    root = Path(__file__).resolve().parent
    base = project["state_dir"]
    slug = project["repository"].casefold().replace("/", "-")
    uid = hashlib.sha256(project["repository"].casefold().encode()).hexdigest()[:12]
    for job, script, calendar in (
        ("hourly", "patrol.py", {"Minute": 0}),
        ("digest", "digest.py", {"Hour": 17, "Minute": 0}),
    ):
        label = f"local.repo-patrol.{slug}.{uid}.{job}"
        command = [sys.executable, "-B", str(root / script)]
        if job == "hourly" and not project.get("write", False):
            command.append("--read-only")
        yield dict(
            Label=label,
            ProgramArguments=command,
            WorkingDirectory=str(root),
            StartCalendarInterval=calendar,
            EnvironmentVariables={
                "PATROL_CONFIG": str(config),
                "PATH": os.environ.get("PATH", os.defpath),
            },
            StandardOutPath=str(base / (job + ".stdout.log")),
            StandardErrorPath=str(base / (job + ".stderr.log")),
        )


def launch(*args, probe=False):
    r = subprocess.run(
        ["/bin/launchctl", *args], capture_output=True, text=True, timeout=30
    )
    if r.returncode:
        if probe and (r.returncode in (3, 113) or "Could not find service" in r.stderr):
            return None
        raise RuntimeError(
            f"launchctl {args[0]} 失败 {r.returncode} {r.stderr.strip()}"
        )
    return r.stdout


def publish(path, body):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        p = Path(tmp) / path.name
        p.write_bytes(body)
        p.replace(path)


def activate(config, write=False):
    """Install both jobs as a pair. Restore prior managed jobs on failure."""
    domain = f"gui/{os.getuid()}"
    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    settings.require_config(write=write)
    jobs = list(specs(config))
    if not write and "--read-only" not in jobs[0]["ProgramArguments"]:
        jobs[0]["ProgramArguments"].append("--read-only")
    with ExitStack() as undo:
        for job in jobs:
            label = job["Label"]
            path = agents / (label + ".plist")
            key = domain + "/" + label
            info = launch("print", key, probe=True)
            old = None
            if path.is_symlink():
                raise ValueError("调度文件不能是符号链接")
            if path.exists():
                old = path.read_bytes()
                prev = plistlib.loads(old)
                if (
                    prev.get("Label") != label
                    or prev.get("EnvironmentVariables", {}).get("PATROL_CONFIG")
                    != job["EnvironmentVariables"]["PATROL_CONFIG"]
                ):
                    raise ValueError(f"已有其他配置管理的调度 {label}")
            if info is not None:
                if not old or f"path = {path}" not in {
                    line.strip() for line in info.splitlines()
                }:
                    raise ValueError(f"请先停用其他位置加载的任务 {label}")
                launch("bootout", key)
                undo.callback(launch, "bootstrap", domain, str(path))
            if old is None:
                undo.callback(path.unlink, missing_ok=True)
            else:
                undo.callback(publish, path, old)
            publish(path, plistlib.dumps(job))
            launch("bootstrap", domain, str(path))
            undo.callback(launch, "bootout", key)
            launch("print", key)
        undo.pop_all()
    for job in jobs:
        print("已加载", job["Label"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--destination", type=Path, default=Path("launchd"))
    args = parser.parse_args()
    os.umask(0o077)
    jobs = list(specs(args.config))
    for job in jobs:
        path = args.destination / (job["Label"] + ".plist")
        if path.exists() and plistlib.loads(path.read_bytes()) != job:
            parser.error(f"已有不同的任务配置，换一个输出目录再比较 {path}")
    args.destination.mkdir(parents=True, exist_ok=True)
    for job in jobs:
        Path(job["StandardOutPath"]).parent.mkdir(parents=True, exist_ok=True)
        path = args.destination / (job["Label"] + ".plist")
        if not path.exists():
            with path.open("xb") as f:
                plistlib.dump(job, f)
        print(path.resolve())


if __name__ == "__main__":
    main()
