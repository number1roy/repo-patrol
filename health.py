"""Read-only aggregation of finished rounds and current backlog."""

from collections import Counter
from html import escape
import datetime as dt
import settings as cfg


def flags(samples, rows, now, out=None):
    alarms = {}

    def streak(predicate):
        total = 0
        for sample in reversed(samples):
            if not predicate(sample):
                break
            total += 1
        return total

    zero = streak(lambda x: x.get("复核", [0, 0])[1] > 0 and not x["复核"][0])
    if zero >= 2:
        alarms["复核"] = (
            "严重 · 连续三轮以上完整复核为零"
            if zero >= 3
            else "警告 · 连续两轮完整复核为零"
        )
    if streak(lambda x: x.get("分析", [0, 0])[1] > 0 and not x["分析"][0]) >= 3:
        alarms["分析"] = "严重 · 连续三轮分析执行全部失败"
    if streak(lambda x: x.get("扫描") == [0, 1]) >= 2:
        alarms["扫描"] = "严重 · 连续两轮扫描失败"
    if samples and samples[-1].get("耗时", 0) >= 45 * 60:
        alarms["耗时"] = "警告 · 上轮运行已达 45 分钟"
    for r in rows:
        if r["kind"] != "PR" or r["status"] in ("暂不处理", "建议合入"):
            continue
        age = (now - r.get("progress", r["date"])).total_seconds() / 3600
        key = r["n"]
        if r["status"] == "需要人工确认" and age >= 48:
            alarms[key] = f"重点 · #{key} 人工确认已停滞 48 小时"
        elif age >= 24:
            alarms[key] = f"警告 · #{key} 已超过 24 小时无进展"
        elif (
            r.get("overdue")
            and r["status"] == "等待检视"
            and "已触发" in r.get("info", "")
        ):
            alarms[key] = f"警告 · #{key} 等待机器人超过两小时"
    if out:
        day = (now - dt.timedelta(hours=18)).date()
        if day >= cfg.CFG["start"].date() and not (out / f"daily-{day}.html").exists():
            alarms["日报"] = "严重 · 应生成的日报缺失"
        friday = day - dt.timedelta(days=(day.weekday() - 4) % 7)
        if (
            friday >= cfg.CFG["start"].date()
            and not (out / f"weekly-{friday}.eml").exists()
        ):
            alarms["周报"] = "严重 · 请核对本周草稿是否已生成或移走"
    return alarms


def samples(runs):
    from digest import run_metrics

    result = []
    for _, _, duration, path in runs:
        text = path.read_text()
        m = run_metrics(text) or {}
        m["扫描"] = [int("两路分页完整" in text), 1]
        m["耗时"] = duration
        result.append(m)
    return result


def changes(db, current, now):
    import patrol as v
    import json

    previous = json.loads(v.get(db, "告警状态") or "{}")
    active = {
        k: dict(
            text=msg, since=previous[k]["since"] if k in previous else now.isoformat()
        )
        for k, msg in current.items()
    }
    new = [
        item["text"]
        for k, item in active.items()
        if previous.get(k, {}).get("text") != item["text"]
    ]
    cleared = [item["text"] for k, item in previous.items() if k not in active]
    v.put(db, "告警状态", v.dump(active))
    return new, cleared


def activity(samples):
    current = [m for m in samples if m.get("口径") == "2.4"]
    if not current:
        return ""

    def count(k):
        return sum(m.get(k, 0) for m in current)

    return f"<p>V2.4 实际分析批次 {sum(m.get('分析', [0, 0])[1] for m in current)}　批次复用 {count('批次复用')}　结论复用 {count('结论复用')}　续检完成 {count('续检完成')}　续检中 {count('续检中')}　复核失败 {count('复核失败')}</p>"


def panel(runs, rows, now, out):
    history = samples(runs[-12:])
    alarms = flags(history, rows, now, out)
    latest = history[-1] if history else {}

    def rate(key):
        ok, total = latest.get(key, [0, 0])
        return f"{ok}/{total}" if total else "暂无"

    system = (
        "待核实"
        if not history
        else "异常"
        if not latest["扫描"][0] or latest.get("技术异常")
        else "正常"
        if "技术异常" in latest
        else "旧版记录，见分项"
    )
    return (
        f"<section><strong>系统运行　{system}</strong><p>上轮处理 {rate('处理')}　完整复核 {rate('复核')}　分析执行 {rate('分析')}　报告生成 {rate('报告')}</p>"
        + "".join(
            '<p style="color:#9b3415">' + escape(t) + "</p>" for t in alarms.values()
        )
        + activity([latest])
        + observation(runs)
        + "</section>"
    )


def summary(rows, start, now, runs):
    active = [r for r in rows if r["kind"] == "PR" and r["status"] != "暂不处理"]
    kinds = Counter(r["status"] for r in active)
    pending = "　".join(escape(k) + " " + str(n) for k, n in sorted(kinds.items()))
    outcomes = {}
    restored = set()
    recovered = set()
    history = samples(runs)
    modern = any(m.get("口径") == "2.4" for m in history)
    for sample in history:
        if not modern or sample.get("口径") == "2.4":
            outcomes.update(sample.get("条目", {}))
        restored.update(sample.get("补读", []))
        recovered.update(sample.get("恢复", []))
    covered = [r["coverage"] for r in active if r.get("coverage")]
    count = sum(len(c.get("analyzed", [])) for c in covered)
    total = sum(c["total"] for c in covered)
    valid = sum(x in ("需要修改", "建议合入", "等待 CI") for x in outcomes.values())
    rate = f"{valid}/{len(outcomes)}" if outcomes else "暂无"
    stale = [r for r in active if (now - r.get("progress", r["date"])).days >= 1]
    days = 7 if (now - start).days >= 1 else 1
    aged = [r for r in stale if (now - r.get("progress", r["date"])).days >= days]
    marked = [x for x in history if "技术异常" in x]
    errors = Counter(err.split()[-1] for m in marked for err in m["技术异常"])
    reasons = "、".join(
        escape(k) + " " + str(n) + " 次" for k, n in errors.most_common(6)
    ) or ("无" if marked else "暂无新版记录")
    manual = sum(x == "需要人工确认" for x in outcomes.values())
    intervention = f"{manual}/{len(outcomes)}" if outcomes else "暂无"
    return (
        ("<p>有效结论与人工确认仅统计 V2.4 实际复核。</p>" if modern else "")
        + f"<p>技术异常分类　{reasons}　人工确认（去重） {intervention}</p>"
        f"<h2>复核进展与积压</h2><p>本期有效结论（按 PR 去重） {rate}　补读成功 {len(restored)} 项　故障恢复 {len(recovered)} 项</p><p>当前开放 PR　{pending or '无'}　已分析文件 {str(count) + '/' + str(total) if total else '暂无'}</p><p>超过 {days} 天未推进　"
        + ("、".join("#" + escape(r["n"]) for r in aged) or "无")
        + "</p>"
    )


def observation(runs):
    """First four completed hours and first 24 wall-clock hours after rollout."""
    grouped = {}
    for t, ok, seconds, path in runs:
        entry = samples([(t, ok, seconds, path)])[0]
        if "技术异常" in entry:
            grouped[t.replace(minute=0, second=0, microsecond=0)] = entry
    if not grouped:
        return ""
    first = min(grouped)
    lines = []
    for window in (4, 24):
        until = first + dt.timedelta(hours=window)
        records = [entry for t, entry in grouped.items() if t < until]
        elapsed = min(window, int((max(grouped) - first).total_seconds() / 3600) + 1)
        scans = sum(x["扫描"][0] for x in records)
        failures = sum(bool(x["技术异常"]) for x in records)
        valid = set()
        for entry in records:
            valid.update(
                k
                for k, status in entry.get("条目", {}).items()
                if status in ("需要修改", "建议合入", "等待 CI")
            )
        label = (
            "观察中"
            if elapsed < window
            else "需排查"
            if failures or scans != window
            else "系统检查通过"
        )
        lines.append(
            f"<p>首 {window} 小时 · {label}　完成 {len(records)}/{elapsed}　完整扫描 {scans}　技术异常 {failures} 轮　曾形成有效结论 {len(valid)} 个 PR</p>"
        )
    return "<details><summary>V2.2 上线观察</summary>" + "".join(lines) + "</details>"


def skip_counts(rows, start, end):
    paused = [r for r in rows if r.get("excluded")]
    fresh = sum(start <= r["date"] < end for r in paused)
    return f"<p>本期新增中主动跳过 {fresh} 个 PR　·　已发现且仍在跳过名单中 {len(paused)} 个 PR（不计入复核待办）</p>"
