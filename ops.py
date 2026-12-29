"""Project-scoped maintenance. Never post to GitCode or run the review model."""

import argparse
from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import digest
import hourly as h
import locks
import patrol as v
import settings as cfg
import install_local

LOG = re.compile(r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.md")
ROOT = Path(__file__).resolve().parent


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check_db(db):
    require(
        db.execute("pragma quick_check").fetchall() == [("ok",)],
        "SQLite 完整性检查失败",
    )
    for table, columns in (
        ("work", "kind,num,created,data"),
        ("patrol_meta", "k,v"),
        ("changes", "t,num,sha,status,reason"),
        ("analysis_cache", "k,v"),
    ):
        db.execute(f"select {columns} from {table} limit 0")
    require(
        not db.execute(
            "select 1 from work where not json_valid(data) or json_type(data) != 'object' limit 1"
        ).fetchone(),
        "队列数据无效",
    )


def readonly(path):
    return closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True))


def doctor(online):
    print("项目", cfg.REPO, "状态目录", v.BASE, "报告目录", v.OUT)
    require(v.BASE.resolve() != v.OUT.resolve(), "状态与报告目录必须分开")
    if h.DB.exists():
        with readonly(h.DB) as db:
            check_db(db)
            print(
                "SQLite 正常，队列条目",
                db.execute("select count(*) from work").fetchone()[0],
            )
    else:
        print("未初始化数据库")
    if not online:
        return
    for tool in ("git", "gitcode", v.CODEX):
        require(shutil.which(tool), f"找不到可执行程序 {tool}")
    cli = subprocess.run([v.CODEX, "exec", "--help"], capture_output=True, timeout=15)
    require(
        cli.returncode == 0 and b"--output-schema" in cli.stdout + cli.stderr,
        "Codex CLI 不支持 --output-schema",
    )
    require(h.api("user")["login"].casefold() == h.USER, "GitCode 登录账号与配置不一致")
    repo = h.api(h.ROOT)
    require(repo["full_name"].casefold() == cfg.REPO.casefold(), "无法核实目标仓库")
    print("GitCode 账号和仓库读取正常，Codex CLI 支持结构化输出")
    permissions = repo.get("permissions") or {}
    print(
        "GitCode 返回的权限",
        ", ".join(k for k in ("pull", "push", "admin") if permissions.get(k))
        or "未声明",
    )


def requeue(db, ids, apply):
    """Grant one extra try to each failed revision, retaining evidence and receipts."""
    excluded = v.excluded_pulls(db)
    selected = []
    with db:
        if apply:
            db.execute("begin immediate")
        for n, raw in db.execute(
            "select num,data from work where kind='pulls' order by length(num),num"
        ):
            if n in excluded or (ids and n not in ids):
                continue
            d = json.loads(raw)
            rev = d.get("versions", {}).get(d.get("sha"), {})
            if (
                d.get("status") != v.MANUAL
                or rev.get("execution") != "失败"
                or not rev.get("failure")
                or not rev.get("failures")
                or rev.get("settled")
            ):
                continue
            selected.append(n)
            if apply:
                if (
                    rev.get("failure") == "差异核对失败"
                    and db.execute(
                        "select 1 from sqlite_master where type='table' and name='pending_pages'"
                    ).fetchone()
                ):
                    db.execute(
                        "delete from pending_pages where num=? and sig=?",
                        (n, rev.get("cache_signature", rev.get("signature"))),
                    )
                rev["failures"] = 1
                rev.pop("retry_after", None)
                rev.update(execution="待续检", complete=False, manual_retry_at=v.iso())
                v.store_decision(db, n, d, v.READ, "已安排一次技术重试，等待下轮复核")
        require(
            not ids.difference(selected),
            "包含不存在、被跳过或非技术失败的 PR，未修改任何条目",
        )
    print(
        "已重新排队" if apply else "可重试",
        ", ".join("#" + n for n in selected) or "无",
    )


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def backup(target):
    target = target.expanduser().resolve()
    require(not target.is_relative_to(ROOT), "请将备份保存在源码目录外")
    require(not target.exists(), "请指定尚不存在的备份目录")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp)
        with readonly(h.DB) as src, closing(sqlite3.connect(stage / h.DB.name)) as dest:
            src.backup(dest)
            check_db(dest)
        for log in v.OUT.glob("*.md"):
            if LOG.fullmatch(log.name) and not log.is_symlink() and log.is_file():
                shutil.copyfile(log, stage / log.name)
        manifest = dict(
            format=1,
            repository=cfg.REPO,
            account=h.USER,
            bot=h.BOT,
            created=v.iso(),
            files={p.name: checksum(p) for p in stage.iterdir()},
        )
        (stage / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2)
        )
        stage.rename(target)
    print("备份完成", target, "请另存项目 TOML，备份包含私有数据")


def restore(folder, undo):
    manifest = json.loads((folder / "manifest.json").read_text())
    require(
        manifest["format"] == 1
        and manifest["repository"].casefold() == cfg.REPO.casefold()
        and manifest["account"] == h.USER
        and manifest["bot"] == h.BOT,
        "备份版本、仓库、登录账号或机器人不匹配",
    )
    files = manifest["files"]
    require(isinstance(files, dict) and h.DB.name in files, "缺少数据库")
    require(
        not any(v.OUT.glob("20??-??-??_??-??-??.md")), "目标已有巡检记录，请选空目录"
    )
    for name, expected in files.items():
        require(name == h.DB.name or LOG.fullmatch(name), "非法备份文件名")
        src = folder / name
        require(src.is_file() and not src.is_symlink(), "缺失文件或符号链接")
        dst = h.DB if name == h.DB.name else v.OUT / name
        with tempfile.TemporaryDirectory(dir=dst.parent) as temp:
            staged = Path(temp) / name
            shutil.copyfile(src, staged)
            require(checksum(staged) == expected, "备份校验失败")
            if dst == h.DB:
                with readonly(staged) as db:
                    check_db(db)
            os.link(staged, dst)
            undo.callback(dst.unlink, missing_ok=True)


def deploy(args):
    require(
        not (args.write and (args.local or args.backup)),
        "导入备份或离线恢复时禁止启用写入",
    )
    cfg.require_config(write=args.write)
    if not args.local:
        require(sys.platform == "darwin", "调度需要 macOS，离线恢复请加 --local")
    if args.backup:
        require(
            not any(
                os.path.lexists(str(h.DB) + s) for s in ("", "-wal", "-shm", "-journal")
            ),
            "目标数据库或日志已存在，禁止覆盖",
        )
    doctor(not args.local)
    with ExitStack() as undo:
        if args.backup:
            restore(args.backup.expanduser(), undo)
        elif not h.DB.exists():
            require(not args.write, "首次部署必须先以只读模式初始化")
            require(
                not any(v.OUT.glob("20??-??-??_??-??-??.md")),
                "存在历史记录但缺少数据库，请恢复备份",
            )
            undo.callback(h.DB.unlink, missing_ok=True)
        with closing(h.connect()) as db:
            v.init(db)
            check_db(db)
            page = digest.view(db)
        board = v.OUT / "index.html"
        if board.exists():
            undo.callback(v.atomic, board, board.read_text())
        else:
            undo.callback(board.unlink, missing_ok=True)
        v.atomic(board, page)
        if not args.local:
            install_local.activate(cfg.CONFIG, args.write)
        undo.pop_all()
    print(
        "离线恢复完成，未变更调度"
        if args.local
        else ("写入调度已启用" if args.write else "只读调度已启用"),
        board,
    )


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="action", required=True)
    cmd.add_parser("doctor").add_argument("--offline", action="store_true")
    cmd.add_parser("backup").add_argument("target", type=Path)
    d = cmd.add_parser("deploy")
    d.add_argument("--backup", type=Path)
    d.add_argument(
        "--local", action="store_true", help="只恢复数据和看板，不联网或改动调度"
    )
    d.add_argument("--write", action="store_true", help="另需配置 write=true")
    r = cmd.add_parser("retry")
    r.add_argument("ids", nargs="*")
    r.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    cfg.require_config()
    if args.action == "doctor":
        os.environ["PATH"] = (
            str(v.BASE / "bin") + os.pathsep + os.environ.get("PATH", os.defpath)
        )
        return doctor(not args.offline)
    v.setup()
    with locks.acquire(v.BASE / "lock", 0), locks.acquire(v.BASE / "digest.lock", 0):
        if args.action == "deploy":
            return deploy(args)
        require(h.DB.is_file(), "项目还没有数据库")
        if args.action == "backup":
            return backup(args.target)
        require(not args.apply or args.ids, "实际重试必须指定 PR 编号")
        with closing(sqlite3.connect(h.DB)) as db:
            requeue(db, set(args.ids), args.apply)


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        sys.exit(f"操作失败 {type(exc).__name__} {exc}")
