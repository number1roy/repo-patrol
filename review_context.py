"""Bounded, commit-pinned source context. No checkout, imports or execution."""

import ast
import json
import re
import subprocess
import evidence
import hashlib


SOURCE = re.compile(
    r"(?i)\.(pyi?|c|cc|cpp|cxx|h|hpp|hh|cu|cuh|asc|go|rs|java|js|jsx|ts|tsx|sh)$"
)
SENSITIVE = re.compile(
    r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|github_pat_|gh[pousr]_[a-z0-9]{20,}|"
    r"\b(?:bearer|basic)\s+[a-z0-9+/._=-]{6,}|://[^/\s]+:[^/\s]+@|"
    r"(?:token|password|passwd|pwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|authorization)"
    r"""[\w-]{0,48}['"]?\s*(?::|=)"""
)
HUNK = re.compile(r"^@@ -[0-9,]+ \+(\d+)[^\n]*", re.M)


def positions(patch, start, length):
    # Include a hunk crossing a batch boundary, even inside a very long line.
    end = start + length
    line = None
    offset = 0
    anchors = []
    touched = False
    for row in patch.splitlines(keepends=True):
        if offset >= end:
            break
        offset += len(row)
        header = HUNK.match(row)
        if header:
            line = max(1, int(header[1]))
            touched = False
        elif line is not None:
            if not touched and offset > start and row.startswith(("+", "-")):
                anchors.append(line)
                if len(anchors) == 4:
                    break
                touched = True
            if row.startswith((" ", "+")):
                line += 1
    return anchors or ([line] if line else [])


def snippet(name, source, patch, anchors):
    lines = source.splitlines()
    if not lines or not anchors:
        return ""
    spans = [(a, a) for a in anchors] + [(max(1, a - 3), a + 3) for a in anchors]
    if name.endswith(".py") and len(source) < 250000:
        try:
            tree = ast.parse(source)
            defs = [
                n
                for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            ]
            touched = [
                n for n in defs if any(n.lineno <= a <= n.end_lineno for a in anchors)
            ]
            touched.sort(key=lambda n: n.end_lineno - n.lineno)
            for n in touched[:3]:
                spans.append((n.lineno, min(n.end_lineno, n.lineno + 90)))
            called = {
                getattr(c.func, "id", getattr(c.func, "attr", ""))
                for n in touched[:2]
                for c in ast.walk(n)
                if isinstance(c, ast.Call)
            }
            for n in defs:
                if n.name in called and n not in touched:
                    spans.append((n.lineno, min(n.lineno + 30, n.end_lineno)))
                    if len(spans) >= 6:
                        break
        except (SyntaxError, ValueError, RecursionError):
            pass
    spans.extend((max(1, a - 15), a + 35) for a in anchors)
    calls = set(re.findall(r"(?m)^\+[^+\n]*?\b([A-Za-z_]\w{2,})\s*\(", patch))
    if calls:
        for i, line in enumerate(lines, 1):
            if any(x in calls for x in re.findall(r"\b(\w+)\s*\(", line)) and not any(
                lo <= i <= hi for lo, hi in spans
            ):
                spans.append((max(1, i - 3), i + 7))
                if len(spans) >= 10:
                    break
    output = {}
    for lo, hi in spans:
        for i in range(lo, min(len(lines), hi) + 1):
            output[i] = lines[i - 1][:360]
            if len(output) >= 150:
                break
        if len(output) >= 150:
            break
    return "\n".join(f"{i}: {output[i]}" for i in output)[:5500]


class Context:
    def __init__(self, db, sha, repo, budget):
        self.db = db
        self.sha = sha
        self.repo = repo
        self.budget = budget
        self.remote = 0
        self.local = 0
        self.sources = {}
        self.unavailable = {}
        self.pending = {}

    def load(self, name):
        if name in self.sources:
            return self.sources[name]
        if name in self.unavailable:
            return ""
        for repo in [self.repo, None] if self.repo.is_dir() else [None]:
            if repo:
                if self.local >= 12 or not self.budget(12):
                    continue
                self.local += 1
            else:
                if self.remote >= 2 or not self.budget(155):
                    self.unavailable[name] = "预算不足"
                    break
                self.remote += 1
            try:
                source = evidence.content(name, self.sha, repo)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                if repo:
                    continue
                permanent = isinstance(exc, ValueError) or re.search(
                    r"HTTP (?:401|403|404|410)\b", str(exc)
                )
                self.unavailable[name] = "源码不可用" if permanent else "临时失败"
                break
            # Suppress the entire file, including possible multiline credentials.
            if SENSITIVE.search(source):
                self.unavailable[name] = "敏感内容"
                break
            self.sources[name] = source
            return source
        return ""

    def get(self, name, patch, start=0, block=None):
        if (
            not evidence.valid_path(name)
            or not SOURCE.search(name)
            or re.search(
                r"(?i)(?:^|/)(?:\.env|credentials|id_rsa|secrets?)(?:[./]|$)", name
            )
            or not re.fullmatch("[a-f0-9]{40}", self.sha)
            or not HUNK.search(patch)
        ):
            return ""
        if block is None:
            block = patch
        key = f"上下文26/{self.sha}/{hashlib.sha256(patch.encode()).hexdigest()}/{start}/{len(block)}/{name}"
        row = self.db.execute(
            "select v from analysis_cache where k=?", (key,)
        ).fetchone()
        if row:
            text = json.loads(row[0])
            if not SENSITIVE.search(text):
                return text
        source = self.load(name)
        if not source:
            reason = self.unavailable.get(name)
            if reason in ("预算不足", "临时失败"):
                self.pending[name] = reason
            return ""
        text = snippet(name, source, block, positions(patch, start, len(block)))
        if not text or SENSITIVE.search(text):
            return ""
        with self.db:
            self.db.execute(
                "insert or replace into analysis_cache values(?,?)",
                (key, json.dumps(text, ensure_ascii=False)),
            )
        return text

    def batch(self, group, files):
        self.pending = {}
        result = {}
        left = 9000
        for name, start, block in group:
            if name not in files or name in result or left <= 0:
                continue
            text = self.get(name, files[name], start, block)
            if text:
                result[name] = text[:left]
                left -= len(result[name])
        return result
