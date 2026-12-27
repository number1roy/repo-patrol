"""Local-only PR exclusions. Running a command never contacts GitCode."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import sys

import digest
import hourly as h
import locks
import patrol as v

DEFAULT = "用户指定跳过"


def numbers(text):
    tokens = re.split(r"[,，、\s]+", text.strip())
    if not all(re.fullmatch(r"#?[1-9][0-9]{0,17}", x) for x in tokens):
        raise ValueError("请输入正整数 PR 编号，多个编号可用空格或逗号分隔。")
    return {x.lstrip("#") for x in tokens}


def deadline(text):
    if not text:
        return None
    t = h.datetime.fromisoformat(text)
    t = t.astimezone(h.TZ) if t.tzinfo else t.replace(tzinfo=h.TZ)
    if t <= h.now():
        raise ValueError("恢复时间须晚于当前时间")
    return t.isoformat()


def entries(db):
    meta = json.loads(v.get(db, "skip_details") or "{}")
    return {
        n: meta.get(n, dict(reason=DEFAULT, until=None, at=None))
        for n in sorted(v.excluded_pulls(db), key=int)
    }


def plan(ids, reason=None, until=None):
    if reason is not None and (
        not isinstance(reason, str) or len(reason) > 200 or not reason.isprintable()
    ):
        raise ValueError("原因需为 1 至 200 字的单行文本")
    if until is not None and not isinstance(until, str):
        raise ValueError("恢复时间格式错误")
    return {n: dict(reason=reason or DEFAULT, until=deadline(until)) for n in ids}


def apply(db, action, changes):
    if action not in ("add", "remove", "expire"):
        raise ValueError("操作无效")
    stamp = v.iso()
    changed = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        meta = entries(db)
        history = json.loads(v.get(db, "skip_history") or "[]")
        for n in sorted(changes, key=int):
            old = meta.get(n)
            if action == "add":
                if old:
                    continue
                item = dict(**changes[n], at=stamp)
                meta[n] = item
            else:
                if not old:
                    continue
                if action == "expire" and (
                    not old["until"] or h.stamp(old["until"]) > h.now()
                ):
                    continue
                item = meta.pop(n)
            changed.append(n)
            history.append(dict(num=n, action=action, time=stamp, **item))
            row = db.execute(
                "select data from work where kind='pulls' and num=?", (n,)
            ).fetchone()
            if row:
                data = json.loads(row[0])
                if action == "add":
                    data["excluded_at"] = stamp
                    v.store_decision(
                        db,
                        n,
                        data,
                        v.SKIP,
                        DEFAULT + " · " + item["reason"]
                        if item["reason"] != DEFAULT
                        else DEFAULT,
                    )
                else:
                    start = (
                        data.pop("excluded_at", None)
                        or item["at"]
                        or data.get("changed")
                        or stamp
                    )
                    data["paused_seconds"] = data.get("paused_seconds", 0) + max(
                        0, int((h.stamp(stamp) - h.stamp(start)).total_seconds())
                    )
                    data["resumed_at"] = stamp
                    v.store_decision(
                        db, n, data, v.WAIT, "已移出跳过名单，下轮重新核实"
                    )
            elif action != "add":
                db.execute("delete from patrol_meta where k='full'")
        if changed:
            db.executemany(
                "insert or replace into patrol_meta values(?,?)",
                [
                    ("excluded_pulls", v.dump(sorted(meta, key=int))),
                    ("skip_details", v.dump(meta)),
                    ("skip_history", v.dump(history)),
                ],
            )
    return changed


def update(db, action, text, reason=None, until=None):
    return apply(db, action, plan(numbers(text), reason, until))


def expire(db):
    due = {
        n
        for n, x in entries(db).items()
        if x["until"] and h.stamp(x["until"]) <= h.now()
    }
    return apply(db, "expire", due) if due else []


def export_file(db, path):
    payload = dict(
        repository=h.ROOT,
        items=[
            dict(number=n, reason=x["reason"], until=x["until"])
            for n, x in entries(db).items()
        ],
    )
    with Path(path).expanduser().open("x", encoding="utf8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def import_plan(path):
    obj = json.loads(Path(path).expanduser().read_text())
    if (
        not isinstance(obj, dict)
        or obj.get("repository") != h.ROOT
        or not isinstance(obj.get("items"), list)
    ):
        raise ValueError("文件仓库或格式不匹配")
    result = {}
    for item in obj["items"]:
        if (
            not isinstance(item, dict)
            or "number" not in item
            or set(item) - {"number", "reason", "until"}
        ):
            raise ValueError("条目格式错误")
        ids = numbers(str(item["number"]))
        if len(ids) != 1 or ids & result.keys():
            raise ValueError("每条须有一个不重复的 PR 编号")
        result.update(plan(ids, item.get("reason"), item.get("until")))
    return result


def show(db):
    print("当前 PR 跳过名单")
    for n, x in entries(db).items():
        print("#" + n, x["reason"], x["until"] or "永久")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = ["list", "add", "remove", "history", "export", "import", "menu"]
    parser.add_argument("action", choices=modes, nargs="?", default="list")
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--reason")
    parser.add_argument("--until")
    args = parser.parse_args()
    v.cfg.require_config()
    if not h.DB.is_file():
        raise SystemExit("未找到本机巡检数据库")
    with contextlib.closing(h.connect()) as db:
        action = args.action
        text = " ".join(args.ids)
        if action == "menu":
            show(db)
            choice = input(
                "1 添加　2 恢复　3 历史　4 导出　5 导入　回车退出\n请选择："
            ).strip()
            if choice not in ("1", "2", "3", "4", "5"):
                return
            action = modes[int(choice)]
            if action in ("add", "remove"):
                text = input("PR 编号（可批量）：")
            if action == "add":
                args.reason = input("原因（可留空）：").strip() or None
                args.until = (
                    input("恢复时间（北京时间 YYYY-MM-DD HH:MM，留空永久）：").strip()
                    or None
                )
            if action in ("export", "import"):
                text = input("JSON 路径：").strip()
        if action == "list":
            return show(db)
        if action == "history":
            for x in json.loads(v.get(db, "skip_history") or "[]"):
                print(
                    x["time"],
                    {"add": "添加", "remove": "恢复", "expire": "到期恢复"}[
                        x["action"]
                    ],
                    "#" + x["num"],
                    x["reason"],
                    x.get("until") or "永久",
                )
            return
        if action == "export":
            export_file(db, text)
            print("已导出", text)
            return
        if action == "import":
            changes = import_plan(text)
            action = "add"
        else:
            changes = plan(numbers(text), args.reason, args.until)
        try:
            with locks.acquire(v.BASE / "lock", 0):
                changed = apply(db, action, changes)
        except locks.Busy:
            raise SystemExit("巡检正在运行，名单未修改。请在本轮结束后重试。")
        print("变更数量", len(changed))
        show(db)
        if changed:
            try:
                with locks.acquire(v.BASE / "digest.lock", 0):
                    digest.dashboard(db)
            except Exception as exc:
                print(
                    "名单已保存，看板将在下一轮刷新。",
                    type(exc).__name__,
                    file=sys.stderr,
                )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, h.sqlite3.Error) as exc:
        sys.exit(str(exc))
