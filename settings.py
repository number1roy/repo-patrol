"""One process handles one explicitly chosen GitCode project."""

import datetime as dt
import os
from pathlib import Path
import re
import tomllib

TZ = dt.timezone(dt.timedelta(hours=8))
NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*"


def load(path):
    if path:
        with Path(path).expanduser().open("rb") as f:
            c = tomllib.load(f)
    else:
        # Offline fixture. No network or scheduler actions without a config.
        c = dict(
            repository="example/project",
            account="example-user",
            bot="review-bot",
            start="2026-12-21T11:00:00+08:00",
        )
    for k in ("repository", "account", "bot", "start"):
        if not isinstance(c.get(k), str):
            raise ValueError(f"配置缺少 {k}")
    if not re.fullmatch(NAME + "/" + NAME, c["repository"]):
        raise ValueError("仓库格式应为 owner/repo")
    for k in ("account", "bot", "approval_bot"):
        if k in c:
            if not re.fullmatch(NAME, c[k]):
                raise ValueError(k)
            c[k] = c[k].casefold()
    t = dt.datetime.fromisoformat(c["start"])
    if not t.tzinfo:
        raise ValueError("起点必须有时区")
    c["start"] = t.astimezone(TZ)
    if type(c.get("write", False)) != bool:
        raise ValueError("write 必须为布尔值")
    if (
        type(c.get("include_active_legacy_pr", False)) is not bool
        or c.get("legacy_read_only", True) is not True
    ):
        raise ValueError("历史 PR 仅支持只读跟踪")
    workers = c.get("agent_workers", 3)
    if type(workers) is not int or not 1 <= workers <= 6:
        raise ValueError("agent_workers 必须为 1 到 6 的整数")
    limit = c.get("large_batches", 6)
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError("large_batches 必须为 1 到 30 的整数")
    days = c.get("legacy_active_days", 14)
    if type(days) is not int or not 1 <= days <= 90:
        raise ValueError("legacy_active_days 必须为 1 到 90 的整数")
    for key in (
        "ci_success",
        "blocking_labels",
        "waiting_labels",
        "tags",
        "recipients",
    ):
        if key in c and (
            not isinstance(c[key], list)
            or not all(
                isinstance(x, str) and x and not any(i in x for i in "\r\n")
                for x in c[key]
            )
        ):
            raise ValueError(key)
    for k, default in [
        ("state_dir", "~/.local/share/repo-patrol"),
        ("output_dir", "~/Repo-Patrol"),
    ]:
        root = Path(c.get(k, default)).expanduser()
        if not root.is_absolute():
            raise ValueError(k + " 必须是绝对路径")
        c[k] = root / c["repository"].casefold()
    return c


CONFIG = os.environ.get("PATROL_CONFIG")
CFG = load(CONFIG)
REPO = CFG["repository"]
BASE = CFG["state_dir"]
OUT = CFG["output_dir"]


def require_config(write=False):
    if not CONFIG:
        raise RuntimeError("请先设置 PATROL_CONFIG 指向项目 TOML 配置")
    if write and not CFG.get("write", False):
        raise RuntimeError("当前配置只允许只读巡检，请使用 patrol.py --audit")
