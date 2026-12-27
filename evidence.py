"""Read-only fallback. Never check out, execute or modify PR content."""

import base64
import os
import tempfile
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import quote
import hourly as h


def valid_path(name):
    return (
        isinstance(name, str)
        and bool(name)
        and not name.startswith("/")
        and all(part not in ("", ".", "..") for part in name.split("/"))
        and "\0" not in name
    )


def check(f, diff):
    if not isinstance(diff, str) or not diff or "\0" in diff:
        return "空差异或二进制"
    lines = diff.splitlines()
    if lines and lines[0].startswith(("diff --git ", "--- ")):
        lines = lines[
            next((i for i, s in enumerate(lines) if s.startswith("@@ ")), len(lines)) :
        ]
    for sign, key in (("+", "additions"), ("-", "deletions")):
        if f.get(key) is not None and sum(
            line.startswith(sign) for line in lines
        ) != int(f[key]):
            return "差异行数不符"
    return ""


def content(name, sha, repo=None):
    if not valid_path(name) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("无效文件或版本")
    if repo:
        data = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "blob", sha + ":" + name],
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"},
            capture_output=True,
            timeout=8,
            check=True,
        ).stdout
    else:
        raw = h.api(h.ROOT + "/contents/" + quote(name, safe="/") + "?ref=" + sha)
        if (
            not isinstance(raw, dict)
            or raw.get("encoding") != "base64"
            or raw.get("type", "file") != "file"
        ):
            raise ValueError("文件内容不可用")
        data = base64.b64decode("".join(raw["content"].split()), validate=True)
        if raw.get("size") is not None and len(data) != int(raw["size"]):
            raise ValueError("文件大小不符")
    if len(data) > 1500000 or b"\0" in data:
        raise ValueError("二进制或超大文件")
    return data.decode("utf8")


def rebuild(f, p, repo=None):
    base = (p.get("base") or {}).get("sha", "")
    head = p["head"]["sha"]
    if not all(re.fullmatch("[0-9a-f]{40}", s or "") for s in (base, head)):
        raise ValueError("缺少完整版本")
    if any(f.get(k) is None for k in ("additions", "deletions")):
        raise ValueError("缺少行数基准")
    name = f["filename"]
    patch = f.get("patch") if isinstance(f.get("patch"), dict) else {}
    old_name = f.get("previous_filename") or patch.get("old_path") or name
    before = (
        ""
        if f.get("status") in ("added", "new") or patch.get("new_file") is True
        else content(old_name, base, repo)
    )
    after = (
        ""
        if f.get("status") in ("removed", "deleted")
        or patch.get("deleted_file") is True
        else content(patch.get("new_path") or name, head, repo)
    )
    with tempfile.TemporaryDirectory() as tmp:
        for label, text in (("before", before), ("after", after)):
            (Path(tmp) / label).write_bytes(text.encode("utf8"))
        proc = subprocess.run(
            [
                "git",
                "diff",
                "--no-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--",
                "before",
                "after",
            ],
            cwd=tmp,
            capture_output=True,
            timeout=10,
        )
        if proc.returncode != 1 or b"\n@@ " not in proc.stdout:
            raise ValueError("无法重建文本差异")
        diff = proc.stdout.decode("utf8").split("\n", 4)[-1]
    if check(f, diff):
        raise ValueError("重建差异不符")
    return diff


def collect(n, p, budget, db=None, signature="", repo=None):
    result = {}
    missing = {}
    deadlines = []
    restored = []
    seen = set()
    pages = 0
    persist = (
        db is not None and bool(signature) and bool((p.get("base") or {}).get("sha"))
    )
    if persist:
        with db:
            db.execute(
                "create table if not exists pending_pages(num text,sig text,page integer,body text,primary key(num,sig,page))"
            )
            db.execute(
                "delete from pending_pages where num=? and sig<>?", (n, signature)
            )
    for page in range(1, 501):
        prior = (
            db.execute(
                "select body from pending_pages where num=? and sig=? and page=?",
                (n, signature, page),
            ).fetchone()
            if persist
            else None
        )
        if prior:
            rows = json.loads(prior[0])
        else:
            budget(50)
            rows = h.api(f"{h.ROOT}/pulls/{n}/files?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("文件列表无效")
        if persist and not prior and (page > 1 or len(rows) >= 100):
            with db:
                db.execute(
                    "insert or replace into pending_pages values(?,?,?,?)",
                    (n, signature, page, json.dumps(rows, ensure_ascii=False)),
                )
        for f in rows:
            name = f["filename"]
            if not valid_path(name) or name in seen:
                raise ValueError("文件分页重复或路径无效")
            seen.add(name)
            patch = f.get("patch")
            diff = patch.get("diff") if isinstance(patch, dict) else patch
            reason = check(f, diff)
            if (
                f.get("too_large")
                or isinstance(patch, dict)
                and any(patch.get(k) for k in ("too_large", "collapsed", "truncated"))
            ):
                reason = "差异被截断"
            if reason:
                if p is None:
                    raise ValueError(reason + " " + name)
                key = "补读/" + signature + "/" + name
                saved = (
                    db.execute(
                        "select v from analysis_cache where k=?", (key,)
                    ).fetchone()
                    if db
                    else None
                )
                cached = json.loads(saved[0]) if saved else None
                now = h.now()
                retry = cached if isinstance(cached, dict) else {}
                if retry and h.stamp(retry["retry_at"]) > now:
                    deadlines.append(retry["retry_at"])
                    missing[name] = reason + "，缺少可核对的版本内容"
                    continue
                diff = cached if isinstance(cached, str) else None
                if not diff:
                    budget(110)
                    diff = None
                    for local in (
                        [None, repo] if repo and Path(repo).is_dir() else [None]
                    ):
                        try:
                            diff = rebuild(f, p, local)
                            break
                        except (
                            KeyError,
                            TypeError,
                            ValueError,
                            subprocess.CalledProcessError,
                        ):
                            pass
                        except (RuntimeError, subprocess.TimeoutExpired) as exc:
                            if (
                                not local
                                and "HTTP 404" not in str(exc)
                                and "HTTP 400" not in str(exc)
                            ):
                                if repo and Path(repo).is_dir():
                                    try:
                                        diff = rebuild(f, p, repo)
                                    except (ValueError, subprocess.SubprocessError):
                                        raise exc
                                    break
                                raise
                    value = diff
                    if not diff:
                        day = now.date().isoformat()
                        count = 1 + (retry["count"] if retry.get("day") == day else 0)
                        due = now + h.timedelta(hours=2)
                        if count >= 3:
                            due = max(
                                due,
                                (now + h.timedelta(days=1)).replace(
                                    hour=0, minute=0, second=0, microsecond=0
                                ),
                            )
                        value = dict(day=day, count=count, retry_at=due.isoformat())
                        deadlines.append(value["retry_at"])
                    if db:
                        with db:
                            db.execute(
                                "insert or replace into analysis_cache values(?,?)",
                                (key, json.dumps(value)),
                            )
                    if not diff:
                        missing[name] = reason + "，缺少可核对的版本内容"
                        continue
                restored.append(name)
            result[name] = diff
        pages += 1
        if len(rows) < 100:
            break
    else:
        raise ValueError("文件分页超限")
    if not seen:
        raise ValueError("无可读文件")
    if (
        p
        and p.get("changed_files") is not None
        and len(seen) != int(p["changed_files"])
    ):
        raise ValueError("文件数不符")
    return result, dict(
        total=len(seen),
        read=len(result),
        missing=missing,
        retry_at=min(deadlines, default=None),
        restored=restored,
        files=sorted(seen),
        pages=pages,
    )
