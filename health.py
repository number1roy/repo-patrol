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

    def no_review(m):
        if m.get("口径") in ("2.5", "2.6", "2.7"):
            return m.get("复核失败", 0) > 0 and not m.get("执行完成", [0, 0])[0]
        return m.get("复核", [0, 0])[1] > 0 and not m["复核"][0]

    zero = streak(no_review)
    if streak(lambda m: m.get("未启动批次", 0) > 0) >= 2:
        alarms["排队"] = "警告 · 连续两轮有 PR 未完成首批分析，检查排队和耗时"
    if streak(lambda m: bool(m.get("格式诊断"))) >= 2:
        alarms["格式"] = "警告 · 连续两轮出现 AI 输出格式错误"
    if zero >= 2:
        alarms["复核"] = (
            "严重 · 连续三轮以上完整复核为零"
            if zero >= 3
            else "警告 · 连续两轮完整复核为零"
        )
    if streak(lambda m: m.get("预算中断", 0) > 0) >= 2:
        alarms["预算"] = "警告 · 连续两轮分析因预算中断，已安排续检"
    if (
        streak(
            lambda x: (
                x.get("分析", [0, 0])[1] > x.get("分析格式失败", 0) and not x["分析"][0]
            )
        )
        >= 3
    ):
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
        if r.get("fault"):
            alarms["故障/" + key] = f"未恢复 · #{key} {r['fault']}"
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
    current = [m for m in samples if m.get("口径") in ("2.4", "2.5", "2.6", "2.7")]
    if not current:
        return ""

    def count(k):
        return sum(m.get(k, 0) for m in current)

    latest = [m for m in current if m.get("口径") in ("2.5", "2.6", "2.7")]

    def ratio(key):
        ok = sum(x[key][0] for x in latest)
        total = sum(x[key][1] for x in latest)
        return f"{ok}/{total}" if total else "暂无"

    detail = ""
    if latest:
        detail = (
            f"<p>复核执行完成 {ratio('执行完成')}　代码覆盖完整 {ratio('代码覆盖')}　证据充分 {ratio('证据充分')}　建议合入 {count('合入建议')} 次</p>"
            f"<p>预算中断 {count('预算中断')} 次　未完成首批 {count('未启动批次')} 次　AI 累计调用 {count('AI秒'):.0f} 秒　等待回读 {count('等待秒'):.0f} 秒　格式错误 {sum(len(m.get('格式诊断', [])) for m in latest)} 次　即时恢复 {sum(len(m.get('格式恢复', [])) for m in latest)} 次</p>"
        )
        traced = [m for m in latest if m.get("口径") == "2.7"]
        if traced:
            stats = Counter()
            for m in traced:
                stats.update(m.get("证据归因", {}))
            total = sum(m["执行完成"][0] for m in traced)

            def fraction(key, den):
                return f"{stats[key]}/{den}" if den else "暂无"

            detail += f"""<p>证据归因（V2.7 起，按完成次数）　原始报告缺口 {fraction("报告缺口", total)}　本机新增缺口 {fraction("本机新增缺口", total)}　必要证据无缺口 {fraction("必要证据无缺口", total)}　报告放行但本机未通过 {fraction("报告放行但本机未通过", total)}　新增阻塞项 {stats["新增阻塞项"]} 项　上下文重试读取成功 {fraction("补读成功", stats["补读尝试"])}　追加续检 {sum(len(m.get("追加续检", [])) for m in traced)} 次</p>"""
        if any("并发上限" in m for m in latest):
            detail += (
                f"<p>Agent 并发峰值 {max(m.get('并发峰值', 0) for m in latest)}　"
                f"整改分析 {count('整改分析')} 次　整改复用 {count('整改复用')} 项　"
                f"补读无新增 {count('无新增补读')} 次。并行任务的累计用时可能超过巡检实际时长。</p>"
            )
        seconds = Counter()
        for sample in latest:
            seconds.update(sample.get("分项秒", {}))
        if seconds:
            detail += (
                "<p>PR 处理耗时（每次处理只计一类） "
                + "　".join(f"{escape(k)} {t:.1f} 秒" for k, t in seconds.most_common())
                + f"</p><p>基线变化但差异未变 {sum(len(m.get('差异未变', [])) for m in latest)} 次　仅可读部分未变 {sum(len(m.get('可读差异未变', [])) for m in latest)} 次　跨基线复用 {count('跨基线复用')} 批</p>"
            )
        reasons = Counter(
            label
            for m in latest
            for labels in m.get("重算原因", {}).values()
            for label in labels
        )
        if reasons:
            detail += (
                "<p>重算原因（可重叠） "
                + "　".join(
                    escape(label) + " " + str(n) for label, n in reasons.most_common()
                )
                + "</p>"
            )
        detail += f"<p>版本或讨论变化 {count('版本变化')} 次　每轮预算 50 分钟　平均处理 {sum(m.get('巡检秒', 0) for m in latest) / len(latest) / 60:.1f} 分钟</p>"
    return (
        detail
        + f"<p>V2.4 起实际分析批次 {sum(m.get('分析', [0, 0])[1] for m in current)}　批次复用 {count('批次复用')}　结论复用 {count('结论复用')}　续检完成 {count('续检完成')}　续检中 {count('续检中')}　复核失败 {count('复核失败')}</p>"
    )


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
        if not latest["扫描"][0]
        else "局部异常"
        if latest.get("技术异常")
        else "正常"
        if "技术异常" in latest
        else "旧版记录，见分项"
    )
    legacy = (
        ""
        if latest.get("口径") in ("2.5", "2.6", "2.7")
        else "旧口径复核完整 " + rate("复核") + "　"
    )
    return (
        f"<section><strong>系统运行　{system}</strong><p>上轮处理 {rate('处理')}　{legacy}分析执行 {rate('分析')}　报告生成 {rate('报告')}</p>"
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
    modern = any(m.get("口径") in ("2.4", "2.5", "2.6", "2.7") for m in history)
    for sample in history:
        if not modern or sample.get("口径") in ("2.4", "2.5", "2.6", "2.7"):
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
        ("<p>有效结论与人工确认仅统计 V2.4 起的实际复核。</p>" if modern else "")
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
