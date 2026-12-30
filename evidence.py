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


class PageError(ValueError):
    def __init__(self, code, message, page, cached):
        super().__init__(message)
        self.detail = dict(stage="文件采集", code=code, page=page, cached=cached)


def git_read(repo, *args):
    # The local repository is a source of objects only. No checkout, implicit
    # downloads, replacement objects, external diff drivers or working tree.
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        timeout=15,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={
            **os.environ,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
    ).stdout


def has_commits(repo, *ids):
    if (
        not repo
        or not Path(repo).is_dir()
        or not all(isinstance(x, str) and re.fullmatch("[0-9a-f]{40}", x) for x in ids)
    ):
        return False
    try:
        return all(
            git_read(repo, "cat-file", "-t", x).strip() == b"commit" for x in set(ids)
        )
    except (OSError, subprocess.SubprocessError):
        return False


def git_manifest(repo, base, head, merge):
    """Return the local diff, None if unavailable or False on contradictory evidence."""
    if not has_commits(repo, base, head):
        return None
    try:
        shallow = (
            git_read(repo, "rev-parse", "--is-shallow-repository").strip() == b"true"
        )
        if shallow:
            # For a shallow object cache the pinned compare must attest the
            # merge base. Never assume the target tip is the fork point.
            if not has_commits(repo, merge):
                return None
        else:
            ancestors = (
                git_read(repo, "merge-base", "--all", base, head).decode().splitlines()
            )
            if len(ancestors) != 1 or (merge and merge != ancestors[0]):
                return False
            merge = ancestors[0]
        raw = (
            git_read(
                repo,
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-status",
                "-z",
                merge,
                head,
                "--",
            )
            .decode("utf-8")
            .split("\0")
        )
        if raw.pop() or len(raw) % 2:
            return False
        files = dict(zip(raw[1::2], raw[::2]))
        if len(files) * 2 != len(raw):
            return False
        return files
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


def git_paths(repo, base, head, merge, paths):
    files = git_manifest(repo, base, head, merge)
    if not isinstance(files, dict):
        return files
    expanded = set(paths)
    for name, old in paths.items():
        if old and old != name:
            if (
                not valid_path(old)
                or old in expanded
                or files.get(old) != "D"
                or files.get(name) != "A"
            ):
                return False
            expanded.add(old)
    return expanded == set(files)


def confirm_paths(p, names, budget, repos=(), paths=None, probe=None):
    base = ((p or {}).get("base") or {}).get("sha")
    head = ((p or {}).get("head") or {}).get("sha")
    if not all(
        isinstance(x, str) and re.fullmatch("[0-9a-f]{40}", x) for x in (base, head)
    ):
        return False
    budget(155)
    data = h.api(f"{h.ROOT}/compare/{base}...{head}")
    if (
        not isinstance(data, dict)
        or (data.get("base_commit") or {}).get("sha", base) != base
    ):
        return False
    if data.get("truncated") is True:
        merge = (data.get("merge_base_commit") or {}).get("sha")
        if probe is not None:
            probe["merge"] = (
                merge
                if isinstance(merge, str) and re.fullmatch("[0-9a-f]{40}", merge)
                else None
            )
        if paths and set(paths) == names:
            for repo in repos:
                proven = git_paths(repo, base, head, merge, paths)
                if proven is not None:
                    return proven
        return None
    if data.get("truncated") is not False:
        return False
    files = data.get("files")
    return (
        isinstance(files, list)
        and len(files) == len(names)
        and all(isinstance(f, dict) and valid_path(f.get("filename")) for f in files)
        and {f["filename"] for f in files} == names
    )


def file_pages(n, p, budget, db, signature, persist, repos=()):
    paths = {}
    expected = (p or {}).get("changed_files")
    if expected is not None:
        expected = int(expected)
    seen = set()
    previous = None
    used_cache = False
    for page in range(1, 501):
        prior = (
            db.execute(
                "select body from pending_pages where num=? and sig=? and page=?",
                (n, signature, page),
            ).fetchone()
            if persist
            else None
        )
        used_cache |= bool(prior)

        def fail(code, message, **detail):
            if persist:
                with db:
                    db.execute(
                        "delete from pending_pages where num=? and sig=?",
                        (n, signature),
                    )
            error = PageError(code, message, page, used_cache)
            error.detail.update(detail)
            raise error

        def verified():
            probe = {}
            proof = confirm_paths(p, seen, budget, repos, paths, probe)
            if proof is None:
                fail(
                    "COMPARE_TRUNCATED",
                    "文件分页重复或超长，Compare 截断，等待本地 Git 对象",
                    **probe,
                )
            return proof

        if prior:
            try:
                rows = json.loads(prior[0])
            except (ValueError, TypeError):
                fail("PAGE_CACHE_INVALID", "分页缓存损坏")
        else:
            budget(50)
            rows = h.api(f"{h.ROOT}/pulls/{n}/files?per_page=100&page={page}")
        if not isinstance(rows, list) or any(
            not isinstance(f, dict) or not valid_path(f.get("filename")) for f in rows
        ):
            fail("FILE_LIST_INVALID", "文件列表或路径无效")
        names = {f["filename"] for f in rows}
        if len(names) != len(rows):
            fail("PAGE_DUPLICATE", "单页文件重复")
        if names & seen:
            if rows == previous:
                if expected is None and verified():
                    return
                fail("PAGE_REPEATED", "文件分页重复")
            fail("PAGE_OVERLAP", "文件分页部分重复")
        for entry in rows:
            patch = entry.get("patch")
            old = patch.get("old_path") if isinstance(patch, dict) else None
            paths[entry["filename"]] = entry.get("previous_filename") or old
        seen.update(names)
        if not seen:
            fail("FILES_EMPTY", "无可读文件")
        if expected is not None and (
            len(seen) > expected or (len(rows) < 100 and len(seen) != expected)
        ):
            fail("COUNT_MISMATCH", "文件数不符")
        done = len(rows) < 100 or len(seen) == expected
        if len(rows) > 100 and expected is None:
            if not verified():
                fail("COUNT_UNVERIFIED", "超长分页未能独立核对")
            done = True
        if persist:
            with db:
                if done:
                    db.execute(
                        "delete from pending_pages where num=? and sig=? and page>?",
                        (n, signature, page),
                    )
                if not prior and (page > 1 or len(rows) >= 100):
                    db.execute(
                        "insert or replace into pending_pages values(?,?,?,?)",
                        (n, signature, page, json.dumps(rows, ensure_ascii=False)),
                    )
        yield rows
        if done:
            return
        previous = rows
    fail("PAGE_LIMIT", "文件分页超限")


def collect(n, p, budget, db=None, signature="", repo=None, proof_repo=None):
    result = {}
    missing = {}
    deadlines = []
    restored = []
    attributes = {}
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
    for rows in file_pages(n, p, budget, db, signature, persist, (proof_repo, repo)):
        for f in rows:
            name = f["filename"]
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
            # Keep file identity, mode and rename information, never volatile URLs.
            attributes[name] = {
                k: f[k]
                for k in (
                    "previous_filename",
                    "old_path",
                    "new_path",
                    "status",
                    "renamed_file",
                    "new_file",
                    "deleted_file",
                    "a_mode",
                    "b_mode",
                    "old_mode",
                    "new_mode",
                    "blob_id",
                    "target_branch",
                    "source_branch",
                    "additions",
                    "deletions",
                )
                if k in f
            }
            if isinstance(patch, dict):
                attributes[name]["patch"] = {
                    k: patch[k]
                    for k in (
                        "old_path",
                        "new_path",
                        "a_mode",
                        "b_mode",
                        "new_file",
                        "renamed_file",
                        "deleted_file",
                        "added_lines",
                        "removed_lines",
                    )
                    if k in patch
                }
            result[name] = diff
        pages += 1
    return result, dict(
        attributes=attributes,
        total=len(seen),
        read=len(result),
        missing=missing,
        retry_at=min(deadlines, default=None),
        restored=restored,
        files=sorted(seen),
        pages=pages,
    )
