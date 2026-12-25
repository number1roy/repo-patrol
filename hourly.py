"""Hourly GitCode triage for a configured repository. All dates in the queue carry an offset."""

import argparse
import json
import math
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import settings as cfg

TZ = timezone(timedelta(hours=8))
START = cfg.CFG['start']
ROOT = 'repos/'+cfg.REPO
DB = cfg.BASE/'work.sqlite3'
USER = cfg.CFG['account']
BOT = cfg.CFG['bot']
REPLY = cfg.CFG.get("reply","感谢反馈，已关注到该问题")
TAGS = {"rfc", "kind/task", "bug", "feature", "enhancement", "document", "infra-tooling",
        "installation", "performance", "question", "usage", "chore", "roadmap", "operator",
        "design", "requirement", "communication", "cache", "aclgraph"}


TAGS=set(cfg.CFG.get("tags",TAGS))

def emit(**fields):
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def now():
    return datetime.now(TZ)


def stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("GitCode timestamp without a timezone")
    return dt


def hour_end(dt):
    return dt.astimezone(TZ).replace(minute=0, second=0, microsecond=0)


def in_window(created, start, end):
    return start <= stamp(created) < end


def names(item):
    return {label["name"].strip().casefold() for label in item["labels"]}


def special(issue):
    types = names(issue) | {str(issue.get("issue_type", "")).casefold(),
                            str((issue.get("issue_type_detail") or {}).get("title", "")).casefold()}
    title = issue["title"].strip().casefold()
    if types & {"rfc", "kind/rfc"} or re.match(r"^[\[【(]?\s*rfc(?:\b|[\]】):：])", title):
        return "rfc"
    if types & {"kind/task", "task", "任务", "任务单"} or re.match(
        r"^[\[【(]?\s*(?:task\b|(?:昇腾开源社区)?任务(?:单)?(?:$|[\]】):：\s]))", title
    ):
        return "kind/task"
    return None


def skip_reason(pr):
    state = pr["state"].casefold()
    if state not in {"open", "ready"} or pr.get("merged_at") or pr.get("closed_at") or pr.get("merged"):
        return "closed, merged or other state: " + state
    if (pr["draft"] or pr.get("work_in_progress") or
            (pr.get("mergeable_state") or {}).get("work_in_progress_passed") is False or
            re.match(r"^\s*[\[【(]?(draft|wip)(?:\b|[\]】):：])", pr["title"], re.I)):
        return "draft/WIP"
    if pr["draft"] is not False:
        raise ValueError("unverified draft status")
    labels = names(pr)
    if "lgtm" in labels and labels & {"approved", "approve"}:
        return "approved + lgtm"
    return None


API_METRICS = None


def api(endpoint, payload=None):
    if API_METRICS is not None:
        API_METRICS[1] += 1
    result = _api(endpoint, payload)
    if API_METRICS is not None:
        API_METRICS[0] += 1
    return result


def _api(endpoint, payload=None):
    if payload is not None and any(x in sys.argv for x in ("--read-only","--audit","--prepare","--reconcile")):
        raise RuntimeError("只读模式禁止写入")
    cfg.require_config(write=payload is not None)
    cmd = ["gitcode", "api", endpoint, "--no-interactive", "--no-update-check"]
    body = None
    if payload is not None:
        cmd += ["--method", "POST", "--input", "-"]
        body = json.dumps(payload, ensure_ascii=False).encode()
    for attempt in range(3):
        try:
            result = subprocess.run(cmd, input=body, capture_output=True, timeout=45)
            if result.returncode:
                status = re.search(rb"HTTP \d{3}", result.stderr + result.stdout)
                code = status[0].decode() if status else f"CLI {result.returncode}"
                raise RuntimeError(f"{endpoint}: {code}")
            return json.loads(result.stdout)
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError):
            # Never blindly retry a POST. The next pass first verifies the remote state.
            if body is not None or attempt == 2:
                raise
            time.sleep(2 ** (attempt + 1))


def pages(path):
    seen = set()
    unstable = False
    for page in range(1, 10001):
        sep = "&" if "?" in path else "?"
        rows = api(f"{ROOT}/{path}{sep}per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("invalid list response: " + path)
        if not rows:
            if unstable:
                raise RuntimeError("overlapping pages, rescan needed: " + path)
            return
        ids = {row.get("id", row.get("number")) for row in rows}
        if ids <= seen:
            raise RuntimeError("page repeated, retry needed: " + path)
        unstable |= len(ids) != len(rows) or bool(seen.intersection(ids))
        seen.update(ids)
        yield rows
    raise RuntimeError("pagination did not terminate: " + path)


def connect():
    db = sqlite3.connect(DB, timeout=90)
    db.execute("CREATE TABLE IF NOT EXISTS work(kind TEXT, num TEXT, created TEXT, "
               "data TEXT DEFAULT '{}', PRIMARY KEY(kind,num))")
    return db


def collect(kind, end):
    # Replay the complete interval since installation, including previously late/invisible items.
    count = added = errors = 0
    db = None
    try:
        db = connect()
        for batch in pages(kind + "?state=all&sort=created&direction=desc"):
            with db:
                for item in batch:
                    if kind == "issues" and item.get("pull_request"):
                        continue
                    try:
                        created = item["created_at"]
                        if not in_window(created, START, end):
                            continue
                        num = str(item["number"])
                        if not item["number"] or not re.fullmatch(r"[A-Za-z0-9_-]+", num):
                            raise ValueError("invalid item number")
                    except (KeyError, ValueError, TypeError) as exc:
                        errors += 1
                        emit(kind=kind, invalid_id=item.get("id"), error=str(exc))
                        continue
                    cursor = db.execute("INSERT OR IGNORE INTO work(kind,num,created) VALUES (?,?,?)",
                                        (kind, num, created))
                    count += 1
                    added += cursor.rowcount
        emit(kind=kind, complete=not errors, since_start=count, new=added, errors=errors)
        return not errors
    except Exception as exc:
        emit(kind=kind, complete=False, error=str(exc), saved=added)
        return False
    finally:
        if db is not None:
            db.close()


def pending(db):
    for kind, num, created, raw in db.execute("SELECT kind,num,created,data FROM work ORDER BY created"):
        data = json.loads(raw)
        if not data.get("done"):
            yield kind, num, created, data


def report(db):
    for kind, num, created, data in pending(db):
        emit(kind=kind, number=num, created=created, **data)


def scan(db):
    end = hour_end(now())
    emit(start=max(START, end - timedelta(hours=1)).isoformat(), end_exclusive=end.isoformat(),
         replay_from=START.isoformat())
    with ThreadPoolExecutor(max_workers=2) as pool:
        ok = list(pool.map(lambda kind: collect(kind, end), ("issues", "pulls")))
    report(db)
    if not all(ok):
        raise RuntimeError("incomplete scan, rerun scan; saved work is still pending")


def comments(path):
    return [item for page in pages(path + "/comments") for item in page]


def author(comment):
    return comment["user"]["login"].casefold()


def detail(path, num):
    item = api(f"{ROOT}/{path}")
    if str(item["number"]) != num or not in_window(item["created_at"], START, hour_end(now())):
        raise ValueError("item outside authorized range")
    return item


def handle_issue(num, data, tag):
    path = "issues/" + num
    issue = detail(path, num)
    tag = special(issue) or tag
    if tag not in names(issue):
        if tag not in TAGS:
            raise ValueError("choose an existing topic label")
        try:
            if not any(row["name"] == tag for page in pages("labels") for row in page):
                raise RuntimeError("label unavailable")
            api(f"{ROOT}/{path}/labels", [tag])
        except (RuntimeError, subprocess.TimeoutExpired, ValueError) as exc:
            emit(issue=num, label_error=str(exc))
    live = detail(path, num)
    labelled = tag in names(live)
    silent = bool(special(live)) or tag in {"rfc", "kind/task"}

    def has_reply():
        return any(c["body"].strip() == REPLY and author(c) == USER for c in comments(path))

    if not silent and not data.get("replied"):
        matched = has_reply()
        if not matched:
            result = api(f"{ROOT}/{path}/comments", {"body": REPLY})
            matched = result.get("body", "").strip() == REPLY and bool(result.get("id"))
            if not matched:
                matched = has_reply()
        data["replied"] = matched
    data.update(tag=tag, labelled=labelled, silent=silent,
                done=labelled and (silent or bool(data.get("replied"))))


def own_triggers(history):
    return [c for c in history if c["body"].strip().casefold() == "@" + BOT and author(c) == USER]


def review_request(num, data):
    if data.get("sent"):
        return
    path = "pulls/" + num
    pr = detail(path, num)
    reason = skip_reason(pr)
    if reason:
        data.update(done=True, skipped=reason)
        return
    history = comments(path)
    pr = detail(path, num)
    reason = skip_reason(pr)
    tables = [c for c in history if author(c) == cfg.CFG.get("approval_bot","__disabled__") and "Module Approval Details" in c["body"]]
    if tables and pr.get("updated_at"):
        latest = max(tables, key=lambda c: stamp(c.get("updated_at") or c["created_at"]))
        if (stamp(latest.get("updated_at") or latest["created_at"]) >= stamp(pr["updated_at"]) and
                "All modules have met the lgtm and approve requirements" in latest["body"]):
            reason = "approval table complete"
    if reason:
        data.update(done=True, skipped=reason)
        return
    sha = pr["head"]["sha"]
    if not sha:
        raise ValueError("missing PR head")
    existing = own_triggers(history)
    if existing:
        trigger = max(existing, key=lambda c: stamp(c["created_at"]))
    else:
        started = now().replace(microsecond=0)
        trigger = api(f"{ROOT}/{path}/comments", {"body": "@" + BOT})
        # Some GitCode POST responses omit timestamps. Defer readback to the
        # scheduled poll and keep the receipt so a retry cannot double-post.
        if not isinstance(trigger, dict) or not trigger.get("created_at") or not trigger.get("id"):
            received = now()
            data.update(sent=received.isoformat(), head=sha, reused=False,
                        comment=trigger.get("id") if isinstance(trigger, dict) else None,
                        verify_since=started.isoformat(), due=(received + timedelta(minutes=10)).isoformat())
            return
    sent = stamp(trigger["created_at"])
    due = (sent if existing else max(now(), sent)) + timedelta(minutes=10)
    data.update(sent=sent.isoformat(), comment=trigger["id"], head=sha,
                reused=bool(existing), due=due.isoformat())


def wait_seconds(db):
    due = [stamp(data["due"]) for _, _, _, data in pending(db) if data.get("due")]
    return max(0, math.ceil((max(due, default=now()) - now()).total_seconds()))


def twin_revision(comment, data):
    """The proxy publishes under the trigger owner's login with a signed-off footer."""
    if author(comment) != USER:
        return None
    marker = f"<!-- review-twin:{BOT}:{data['comment']} -->"
    match = re.search(r"(?m)^" + re.escape(BOT) + r" · `([0-9a-f]{10,40})`\s+"
                      + re.escape(marker) + r"\s*\Z", comment["body"])
    return match[1] if match else None


def matches_revision(comment, data, sha):
    # Do not promote a report from a superseded or unknown revision.
    commit = comment.get("commit_id") or (comment.get("position") or {}).get("head_sha")
    if author(comment) == USER:
        revision = twin_revision(comment, data)
        return bool(revision and sha.startswith(revision) and
                    (not commit or sha.startswith(commit)))
    if commit:
        return len(commit) >= 7 and sha.startswith(commit)
    if data["head"] == sha and not data["reused"] and stamp(comment["created_at"]) >= stamp(data["sent"]):
        return True
    return bool(re.search(r"\b" + re.escape(sha) + r"\b", comment["body"], re.I))


def review_result(num, data, finish=None):
    if not data.get("sent"):
        raise ValueError("no confirmed trigger")
    if now() < stamp(data["due"]):
        emit(wait_until=data["due"])
        return
    path = "pulls/" + num
    pr = detail(path, num)
    reason = skip_reason(pr)
    if reason:
        data.update(done=True, skipped=reason)
        return
    history = comments(path)
    if data.get("verify_since"):
        # GitCode may return the discussion ID on POST and a numeric note ID on GET.
        matches = [c for c in own_triggers(history)
                   if stamp(c["created_at"]) >= stamp(data["verify_since"]) and
                   (not data["comment"] or str(data["comment"]) == str(c["id"]) or
                    data["comment"] == c.get("discussion_id"))]
        if len(matches) != 1:
            emit(number=num, unconfirmed_trigger=True, matches=len(matches))
            return
        trigger = matches[0]
        due = max(stamp(data["due"]), stamp(trigger["created_at"]) + timedelta(minutes=10))
        data.update(sent=trigger["created_at"], comment=trigger["id"], due=due.isoformat())
        del data["verify_since"]
        if now() < due:
            emit(wait_until=data["due"])
            return
    fresh = []
    for c in history:
        if c["id"] == data["comment"]:
            continue
        created = stamp(c["created_at"])
        updated = stamp(c.get("updated_at") or c["created_at"])
        start = stamp(data["sent"])
        if (created, int(c["id"])) > (start, int(data["comment"])) or updated > start:
            fresh.append(c)
    pr = detail(path, num)
    sha = pr["head"]["sha"]
    bot_notes = [c for c in fresh if author(c) == BOT or twin_revision(c, data)]
    if finish:
        expected, result_id = finish
        if (expected != sha or skip_reason(pr) or
                not any(str(c["id"]) == result_id and matches_revision(c, data, sha) for c in bot_notes)):
            raise ValueError("verify the current head, status and robot comment")
        data.update(done=True, reviewed=sha, evidence=result_id)
        return
    emit(number=num, head=sha, labels=sorted(names(pr)), mergeable=pr.get("mergeable"),
         changed=sha != data["head"], incremental=len(fresh),
         notes=[(c["id"], author(c)) for c in fresh])
    for c in bot_notes:
        emit(id=c["id"], created=c["created_at"], updated=c.get("updated_at"),
             commit=c.get("commit_id") or twin_revision(c, data),
             matches_head=matches_revision(c, data, sha), body=c["body"])


def act(db, args):
    kind = "issues" if args.command == "issue" else "pulls"
    num = args.num
    if kind == "pulls" and db.execute("select 1 from sqlite_master where name='patrol_meta'").fetchone():
        if db.execute("select 1 from patrol_meta where k='v2_active'").fetchone():
            raise RuntimeError("Use patrol.py for versioned PR handling")
    # Serialize the read-before-write check with the local receipt, even on overlapping runs.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM work WHERE kind=? AND num=?", (kind, num)).fetchone()
        if not row:
            raise ValueError("item not in the scanned queue")
        data = json.loads(row[0])
        if not data.get("done"):
            if kind == "issues":
                handle_issue(num, data, args.tag)
            elif args.command == "pr":
                review_request(num, data)
            elif args.command == "poll":
                review_result(num, data)
            else:
                review_result(num, data, (args.sha, args.comment_id))
            db.execute("UPDATE work SET data=? WHERE kind=? AND num=?",
                       (json.dumps(data), kind, num))
    emit(kind=kind, number=num, **data)


def main():
    cfg.require_config()
    cfg.BASE.mkdir(parents=True,exist_ok=True,mode=0o700)
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("scan", "pending", "delay"):
        subs.add_parser(name)
    for name in ("issue", "pr", "poll", "finish"):
        command = subs.add_parser(name)
        command.add_argument("num")
        if name == "issue":
            command.add_argument("tag")
        if name == "finish":
            command.add_argument("sha")
            command.add_argument("comment_id")
    args = parser.parse_args()
    db = connect()
    if args.command == "pending":
        report(db)
    elif args.command == "delay":
        emit(seconds=wait_seconds(db))
    else:
        if api("user")["login"].casefold() != USER:
            raise RuntimeError("check GitCode CLI account")
        if args.command == "scan":
            scan(db)
        else:
            act(db, args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
