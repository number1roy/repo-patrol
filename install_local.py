"""Generate project-specific macOS LaunchAgents. Never load jobs implicitly."""

import argparse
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
