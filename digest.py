"""Local HTML dashboard, 17:00 daily snapshot and Friday MIME report."""

import datetime as dt
import locks
import hashlib
import json
import re
import statistics
import sys
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from html import escape as esc

import hourly as h
import settings as cfg
import patrol as v
import health as monitoring

OUT = v.OUT
BASE = v.BASE


def run_metrics(data):
    match = re.search(r"^运行指标 (\{[^\n]*\})\s+结束时间 [^\n]+\s*\Z", data, re.M)
    if not match:
        return None
    try:
        record = json.loads(match[1])
        for name in v.counters():
            ok, total = record[name]
            if type(ok) != int or type(total) != int or not 0 <= ok <= total:
                return None
        return record
    except (KeyError, TypeError, ValueError):
        return None


def run_state(data):
    end = re.findall(r"^结束时间 [^ \n]+ 异常项 (.+)$", data, re.M)
    if not end:
        return "执行中"
    if "两路分页完整" not in data or "巡检中断" in data:
        return "执行失败"
    if end[-1] != "无":
        return "部分成功"
    metrics = run_metrics(data)
    if metrics and "技术异常" in metrics:
        return "部分成功" if metrics["技术异常"] else "完全成功"
    if metrics:
        return (
            "完全成功"
            if all(metrics[name][0] == metrics[name][1] for name in v.counters())
            else "部分成功"
        )
    if re.search(
        r"分析失败|分析程序退出异常|报告不完整|未能完整复核|核验未完成|回执不唯一|下轮续检|复核中断|超时重试已耗尽|停止自动留言|报告生成失败",
        data,
    ):
        return "部分成功"
    return "完全成功"


def history():
    records = {}
    runs = []
    for path in sorted(OUT.glob("20??-??-??_??-??-??.md")):
        data = path.read_text()
        t = dt.datetime.strptime(path.stem, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=h.TZ)
        ended = re.search(r"^结束时间 (\S+) 异常项 [^\n]+\s*\Z", data, re.M)
        if ended:
            runs.append(
                (
                    t,
                    run_state(data) == "完全成功",
                    (h.stamp(ended[1]) - t).total_seconds(),
                    path,
                )
            )
        n = None
        for line in data.splitlines():
            m = re.match(r"### \[pulls #(\d+)\]", line)
            if m:
                n = m[1]
            m = re.match(r"([a-f0-9]{10}) (暂不适合合入|适合合入|待检视) (.*)", line)
            if n and m:
                records[n] = (m[1], m[2], m[3], t)
    return records, runs


def level(text):
    found = re.findall(r"P[0-3]", text)
    return min(found) if found else "—"


def snapshot(db):
    records, runs = history()
    excluded = v.excluded_pulls(db)
    rows = []
    for kind, n, created, raw in db.execute(
        "select kind,num,created,data from work order by created desc"
    ):
        d = json.loads(raw)
        issue = kind == "issues"
        sha = d.get("sha") or d.get("head", "")
        current = d.get("versions", {}).get(sha, {})
        old = records.get(n)
        info = d.get("reason", "")
        summary = current.get("summary", "")
        if current.get("findings"):
            summary += " · " + " / ".join(
                x["text"].split("\n")[0] for x in current["findings"]
            )
        for ref, fix in current.get("fixes", {}).items():
            summary += (
                " · "
                + ref[:10]
                + " #"
                + str(fix["comment"])
                + " "
                + fix["status"]
                + " "
                + " ".join(fix["proof"])
            )
        if current.get("evidence"):
            info += f" · 报告 {current['evidence']}"
        coverage = current.get("coverage", {})
        report = current.get("report", {})
        if report:
            summary += (
                " · 机器人风险 " + " / ".join(report["risk"]) if report["risk"] else ""
            )
            if report["score"]:
                summary += " · 评分 " + report["score"]
            if report["count"]:
                summary += " · 机器人未读 " + str(report["count"]) + " 个文件"
            gaps = current.get("gaps") or report["gaps"]
            if current.get("materials"):
                for label, entries in current["materials"].items():
                    if entries and not current.get("evidence_items"):
                        summary += f" · {label}（{len(entries)}） " + " / ".join(
                            entries
                        )
                if current.get("conflicts"):
                    summary += " · 批次整改意见冲突，需人工确认"
            elif gaps:
                summary += " · 待补 " + " / ".join(gaps)
        if coverage:
            summary += f" · {coverage['size']} · 文件总数 {coverage['total']}，已读 {coverage['read']}，已分析 {len(coverage['analyzed'])}，补读 {len(coverage['restored'])}"
            if coverage["missing"]:
                summary += " · 未覆盖 " + " / ".join(
                    k + " " + val for k, val in list(coverage["missing"].items())[:30]
                )
                if coverage.get("retry_at"):
                    summary += " · 最早补读 " + h.stamp(coverage["retry_at"]).strftime(
                        "%m-%d %H:%M"
                    )
            summary += f" · 批次 {coverage['finished']}/{coverage['batches']} · 补充上下文 {len(coverage.get('context_files', []))} 个文件"
            if coverage.get("context_retry_at"):
                summary += (
                    f" · 上下文待重试 {len(coverage['context_pending'])} 个文件，最早 "
                    + h.stamp(coverage["context_retry_at"]).strftime("%m-%d %H:%M")
                )
            if coverage.get("history_unmapped"):
                summary += f" · 整改证据范围不完整或过大，需人工核实 {coverage['history_unmapped']} 项"
            if coverage.get("context_exhausted"):
                summary += f" · 上下文重试已达上限 {len(coverage['context_exhausted'])} 个文件，需人工补充"
        if current.get("deferrals"):
            summary += f" · 连续延后 {current['deferrals']} 轮，连续无进展 {current.get('stalled', 0)} 轮"
        if current.get("last_format_issue"):
            summary += " · 输出校验 " + current["last_format_issue"]
        fault = ""
        if current.get("failure") and current.get("failures"):
            f = current.get("fault", {})
            fault = f"{f.get('stage', '复核')} {f.get('code', current['failure'])} · {current['failures']} 次"
            if f.get("page"):
                fault += (
                    f" · 第 {f['page']} 页 · 缓存命中 {'是' if f['cached'] else '否'}"
                )
            fault += " · " + (
                "等待本地 Git 对象或人工重试"
                if f.get("code") == "COMPARE_TRUNCATED"
                else "重试耗尽，需人工处理"
                if current["failures"] >= 2
                else "待重试"
            )
            summary += f" · {fault} · 首次 {current.get('first_failure', '未知')} · 最近 {current.get('last_failure', '未知')}"
        if current.get("incomplete_reasons"):
            summary += " · 未充分原因 " + "、".join(current["incomplete_reasons"])
        for item in current.get("evidence_items", []):
            batch = f" 第{item['batch']}批" if item["batch"] else ""
            summary += f" · [{item['source']}{batch} / {item['group']} / {item['category']} / {item['state']} / {'阻塞' if item['blocking'] else '不阻塞'}{' / 本批安排补读' if item['automatic'] else ''}] {item['text']}"
        if current.get("execution"):
            summary += (
                " · 执行 "
                + current["execution"]
                + " · 质量 "
                + current.get("quality", "待核实")
                + " · 证据 "
                + current.get("validation", "待核实")
                + " · 主 CI "
                + current.get("ci", "待核实")
                + " · 门禁 "
                + current.get("gate", "待核实").replace(
                    "代码及门禁通过，由有权限的维护者决定", "旧版门禁记录，待复查"
                )
            )
        prior = v.blockers(d, sha)
        verified = v.fixes_verified(prior, current, sha)
        status = d.get("status")
        if status == v.READY and (
            d.get("status_sha") != sha
            or not current.get("complete")
            or current.get("quality") != "通过"
            or not verified
            or not current.get("settled")
            or not report.get("approval")
            or current.get("safety_version") != "2.4"
            or current.get("gate_version") != "2.7"
        ):
            status = v.MANUAL
            info = "结论已失效，需重新核对版本、证据和整改记录"
        if issue:
            status = "已处理" if d.get("done") else "待处理"
            info = d.get("tag", "") + (
                " · 免回复"
                if d.get("silent")
                else " · 已回复"
                if d.get("replied")
                else " · 待确认"
            )
        elif not status:
            if d.get("skipped"):
                status = v.SKIP
                info = d["skipped"]
            elif old and sha.startswith(old[0]):
                summary = old[2]
                status = (
                    v.MANUAL
                    if v.partial(summary) or "截断" in summary
                    else {
                        "适合合入": v.MANUAL,
                        "暂不适合合入": v.FIX,
                        "待检视": v.WAIT,
                    }[old[1]]
                )
                if "等待主 CI" in summary or "主 CI 仍" in summary:
                    status = v.CI
                info = "旧版记录，待重新核实"
            else:
                status = v.WAIT
                info = "旧版记录，待核实"
        if not issue and n in excluded:
            status = v.SKIP
            info = (
                d.get("reason", "用户指定跳过")
                if d.get("status") == v.SKIP
                else "用户指定跳过"
            )
        if status == v.SKIP:
            summary = ""
        since = current.get("first") or d.get("sent") or created
        resumed = h.stamp(d.get("resumed_at") or created)
        age = (h.now() - max(h.stamp(since), resumed)).total_seconds() / 3600
        overdue = (
            "等待超过 2 小时"
            if age >= 2 and status in (v.WAIT, v.READ, v.VERIFY, v.MANUAL)
            else "超过 24 小时"
            if age >= 24 and status == v.FIX
            else ""
        )
        remedied = (
            (
                "已验证"
                if verified
                else "未解决"
                if current.get("remedy") == "未解决"
                else "待核实"
            )
            if prior
            else ""
        )
        rows.append(
            dict(
                n=n,
                title=v.get(db, "title/" + kind + "/" + n) or "",
                updated=d.get("checked", ""),
                coverage=coverage,
                progress=max(
                    resumed,
                    h.stamp(current.get("progress") or d.get("changed") or created),
                ),
                excluded=not issue and n in excluded,
                fault=fault if status != v.SKIP else "",
                approval_watch=d.get("approval_watch")
                if not issue and n not in excluded and status == v.SKIP
                else None,
                changed=d.get("changed", ""),
                versions=d.get("versions", {}),
                previous=old,
                details=[] if status == v.SKIP else current.get("findings", []),
                kind="Issue" if issue else "PR",
                date=h.stamp(created).astimezone(h.TZ),
                sha=sha[:10],
                status=status,
                info=info,
                summary=summary,
                level=level(summary),
                assessed=current.get("assessed"),
                sent=(current.get("attempts") or [{}])[0].get("at"),
                code_reviewed=current.get("code_reviewed", False),
                complete=current.get("complete", False),
                overdue=overdue,
                remedy=remedied,
                link=v.URL + ("issues/" if issue else "pull/") + n,
            )
        )
    return rows, runs


def view(db, scope="总览", now=None, email=False):
    now = now or h.now()
    if scope in ("总览", "日报") and not email:
        import report_views

        return report_views.render(db, scope, now, *snapshot(db), OUT)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if scope != "周报":
        raise ValueError(scope)
    start -= dt.timedelta(days=start.weekday())
    rows, runs = snapshot(db)
    runs = [r for r in runs if start <= r[0] <= now]
    events = list(
        db.execute(
            "select t,num,sha,status,reason from changes where t>=? and t<=? order by t desc",
            (start.isoformat(), now.isoformat()),
        )
    )
    changed = {r[1] for r in events}
    fresh = [r for r in rows if start <= r["date"] < now]
    active = [
        r
        for r in rows
        if r in fresh
        or r["status"] not in (v.SKIP, "已处理")
        or (r["kind"] == "PR" and r["n"] in changed)
    ]
    prs = [r for r in fresh if r["kind"] == "PR"]
    issues = [r for r in fresh if r["kind"] == "Issue"]
    resolved = sum(r["status"] == "已处理" for r in issues)
    eligible = [r for r in prs if r["status"] != v.SKIP]
    complete = sum(r["status"] in (v.FIX, v.READY, v.CI) for r in eligible)
    past = [r for r in active if r["remedy"] and not r["excluded"]]
    fixed = sum(r["remedy"] == "已验证" for r in past)
    avg = round(statistics.mean(r[2] for r in runs)) if runs else 0
    counts = [
        ("成功轮次", f"{sum(r[1] for r in runs)} / {len(runs)}"),
        ("新增 Issue", str(len(issues))),
        ("新增 PR", str(len(prs))),
        (
            "需跟进",
            str(
                sum(
                    r["status"]
                    in [v.WAIT, v.READ, v.VERIFY, v.MANUAL, v.FIX, v.CI, "待处理"]
                    for r in active
                )
            ),
        ),
    ]
    when = start.strftime("%m.%d %H:%M") + " — " + now.strftime("%m.%d %H:%M")
    last = runs[-1][0].strftime("%m.%d %H:00") if runs else "暂无"
    header = f'<div class="top">{cfg.REPO}　 /　 巡检{scope}　 ·　 北京时间</div><h1>{when}</h1><p>最近完成轮次 {last}　·　平均耗时 {avg} 秒　·　含历史待办</p>'
    stats = (
        '<table class="stats"><tr>'
        + "".join(f"<td>{k}<br><b>{x}</b></td>" for k, x in counts)
        + "</tr></table>"
    )

    def ratio(a, b):
        return f"{a}/{b}（{a / b:.0%}）" if b else "暂无样本"

    stats += f"<p>新增 Issue 处理 {ratio(resolved, len(issues))}　 ·　 新增可检 PR 已形成结论 {ratio(complete, len(eligible))}　 ·　 有历史修改意见的跨版本 PR 已验证整改 {ratio(fixed, len(past))}</p>"

    def counts_for(rs):
        return "　".join(
            f"{s} {sum(r['status'] == s for r in rs)}"
            for s in [v.READY, v.CI, v.WAIT, v.READ, v.VERIFY, v.MANUAL, v.FIX, v.SKIP]
        )

    stats += (
        "<p>"
        + counts_for(active)
        + "</p>"
        + health(runs, start, now)
        + monitoring.summary(rows, start, now, runs)
        + monitoring.skip_counts(rows, start, now)
        + corrections(db, start.date(), now.date())
    )
    attempted = [r for r in prs if r["sent"] and not r["excluded"]]
    durations = [
        (h.stamp(r["assessed"]) - h.stamp(r["sent"])).total_seconds() / 60
        for r in attempted
        if r["assessed"] and r["complete"]
    ]
    mean = f"{statistics.mean(durations):.1f} 分钟" if durations else "暂无样本"
    stats += f"<p>新版按当前提交统计 · 已触发项证据充分 {ratio(len(durations), len(attempted))}　 ·　 平均复核耗时 {mean}</p>"
    if runs:
        missing = []
        cur = max(start, h.hour_end(h.START))
        seen = {h.hour_end(t) for t, ok, seconds, path in runs}
        while cur < h.hour_end(now):
            if cur not in seen:
                missing.append(cur.strftime("%m-%d %H:00"))
            cur += dt.timedelta(hours=1)
        if missing:
            stats += "<p>缺少已完成报告　" + "、".join(missing) + "</p>"
    stats += "<p>按已完成巡检与当前队列汇总。跨日待办另计，当前整点仍在运行时不计入成功轮次。</p>"
    warnings = [
        r
        for r in active
        if r["overdue"]
        or (r["level"] in ("P0", "P1") and r["status"] not in (v.READY, v.SKIP))
    ]
    stats += "<h2>优先跟进</h2>" + (
        "　".join(
            f'<span class="flag"><a href="{r["link"]}">#{esc(r["n"])}</a> {r["level"]} {r["overdue"]}</span>'
            for r in warnings
        )
        or "无超时或高优先级待办"
    )
    stats += "<h2>本期趋势</h2><table><tr><th>日期</th><th>成功 / 执行</th><th>新增 PR</th><th>新增 Issue</th><th>涉及 P1</th></tr>"
    for day in sorted({r[0].date() for r in runs} | {r["date"].date() for r in fresh}):
        a = [r for r in runs if r[0].date() == day]
        b = [r for r in prs if r["date"].date() == day]
        stats += f"<tr><td>{day}</td><td>{sum(x[1] for x in a)}/{len(a)}</td><td>{len(b)}</td><td>{sum(r['date'].date() == day for r in issues)}</td><td>{sum(r['level'] == 'P1' for r in b)}</td></tr>"
    stats += "</table><h2>本周复核趋势</h2>"
    for day in sorted({r[0].date() for r in runs}):
        batch = monitoring.samples([r for r in runs if r[0].date() == day])
        outcomes = {}
        for m in batch:
            outcomes.update(m.get("条目", {}))
        if outcomes:
            valid = sum(x in (v.READY, v.FIX, v.CI) for x in outcomes.values())
            stats += f"<p>{day}　有效结论 {ratio(valid, len(outcomes))}　人工确认 {ratio(sum(x == v.MANUAL for x in outcomes.values()), len(outcomes))}</p>"
    stats += "<p>按本期新增 PR 的检视文本统计，同一项可涉及多个主题。</p>"
    for name, pat in [
        ("数值与精度", "精度|溢出"),
        ("跨流与显存", "跨流|缓存|显存|工作区"),
        ("测试与验证", "测试|用例|证据"),
        ("流水线", "CI|流水线"),
        ("材料不完整", "截断|未能读取|缺失"),
    ]:
        stats += f"　{name} {sum(bool(re.search(pat, r['summary'])) for r in prs)}"
    stats += "<p>专项检查建议：精度与整数边界、跨流同步与生命周期、显存峰值、真实执行路径断言、主 CI 与设备回归证据。</p>"

    table = (
        "<h2>条目与维护者待办</h2>"
        + '<table id="rows"><thead><tr><th>条目 / 创建时间</th><th>状态</th><th>证据与后续动作</th></tr></thead><tbody>'
    )
    for r in active:
        item, level0, status = r["kind"], r["level"], r["status"]
        text = esc(r["summary"])
        color = (
            "#ab3226"
            if level0 in ("P0", "P1") or status == v.FIX
            else "#087561"
            if status in (v.READY, "已处理")
            else "#435880"
        )
        table += f"""<tr><td><a href="{r["link"]}">{item} #{esc(r["n"])}</a><br>{r["date"]:%m-%d %H:%M}<br>{esc(r["sha"])}</td><td style="color:{color}"><strong>{status}</strong><br>{level0} {r["overdue"]}</td><td>{esc(r["info"])} {esc(r["remedy"])}<br>{text}</td></tr>"""
    table += "</tbody></table>"
    if events:
        table += "<h2>近期状态变化</h2>" + "".join(
            f"<p>{t[5:16].replace('T', ' ')}　#{esc(n)}　{esc(sha[:10])}　{esc(s)}　{esc(reason)}</p>"
            for t, n, sha, s, reason in events[:30]
        )
    css = """.flag{display:inline-block;margin:2px 0;padding:4px 8px;border-left:3px solid #c67534;background:#fff6ec}body{margin:0;background:#f3f6fa;font:15px/1.65 -apple-system,BlinkMacSystemFont,sans-serif;color:#192e43}main{max-width:1120px;margin:24px auto;padding:32px;background:white;border-radius:16px}.top,a{color:#006e63;font-weight:650}h1{font-size:clamp(22px,4vw,36px);margin:8px 0}p{color:#50637a}h2{font-size:19px;margin:28px 0 10px}table{border-collapse:collapse;width:100%;text-align:left}th,td{padding:12px;border-bottom:1px solid #e0e8ef;vertical-align:top}th{background:#edf2f7}td:first-child{min-width:110px}td:nth-child(2){min-width:94px}td{overflow-wrap:anywhere}.stats{background:#12334b;color:#e9fffa}.stats b{font-size:26px}summary{cursor:pointer}input,select{padding:9px;margin:3px;border:1px solid #bacbd5;border-radius:7px;background:white;font-size:14px}nav{padding:8px 0;position:sticky;top:0;background:white}details[open] summary{color:#557}main{overflow-x:auto}@media(max-width:650px){main{margin:0;padding:10px}td,th{padding:6px;font-size:13px}.stats b{font-size:17px}td:first-child,td:nth-child(2){min-width:70px}}"""
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'
        + cfg.REPO
        + " 巡检"
        + scope
        + "</title><style>"
        + css
        + "</style><body><main>"
        + header
        + stats
        + table
        + "</main>"
        + "</body></html>"
    )


def dashboard(db):
    v.atomic(OUT / "index.html", view(db))


def mail(db, now, config):
    msg = EmailMessage(policy=policy.SMTP)
    msg["Date"] = format_datetime(now)
    msg["Message-ID"] = make_msgid(domain="repo-patrol.local")
    msg["Subject"] = (
        f"{cfg.REPO} 巡检周报 ｜ {(now - dt.timedelta(days=now.weekday())):%Y-%m-%d} 至 {now:%m-%d}"
    )
    if config.get("to"):
        msg["To"] = ", ".join(config["to"])
    msg["X-Unsent"] = "1"
    body = view(db, "周报", now, True)
    from html import unescape

    plain = unescape(
        re.sub(
            r"<[^>]*>",
            "",
            re.sub(
                r"</(?:h1|h2|tr|p|div)>|<br>",
                "\n",
                body.split("<main>")[1].replace("</td>", "  ").replace("</th>", "  "),
            ),
        )
    )
    msg.set_content(plain)
    msg.add_alternative(body, subtype="html")
    return msg


def health(runs, start, now):
    data = [
        p.read_text()
        for t, _, _, p in runs
        if start <= t < h.hour_end(now) + 60 * v.MINUTE
    ]

    def rate(ok, total):
        return f"{ok}/{total}" if total else "暂无"

    stats = [run_state(s) for s in data]
    metrics = [m for s in data if (m := run_metrics(s))]

    modern = [m for m in metrics if m.get("口径") in ("2.4", "2.5", "2.6", "2.7")]

    review_label = "V2.4 复核完整" if modern else "复核完整"

    def metric(name):
        selected = modern if name == "复核" and modern else metrics
        return rate(
            sum(x[name][0] for x in selected if name in x),
            sum(x[name][1] for x in selected if name in x),
        )

    legacy = (
        ""
        if any(m.get("口径") in ("2.5", "2.6", "2.7") for m in modern)
        else review_label + " " + metric("复核") + "　"
    )
    first = max(start, h.hour_end(h.START))
    expected = max(0, int((h.hour_end(now) - first).total_seconds() // 3600) + 1)
    actual = len(
        {
            h.hour_end(
                dt.datetime.strptime(p.stem, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=h.TZ)
            )
            for p in OUT.glob("20??-??-??_??-??-??.md")
            if first.strftime("%Y-%m-%d_%H")
            <= p.stem[:13]
            <= now.strftime("%Y-%m-%d_%H")
        }
    )
    return (
        f'<p class="sub">系统执行　完全成功 {stats.count("完全成功")}　部分成功 {stats.count("部分成功")}　执行失败 {stats.count("执行失败")}　·　启动 {rate(actual, expected)}　扫描完整 {rate(sum("两路分页完整" in s for s in data), len(data))}</p>'
        f'<p class="sub">分项统计（仅含新版记录）　处理成功 {metric("处理")}　{legacy}分析执行 {metric("分析")}　接口成功 {metric("接口")}　报告生成 {metric("报告")}</p>'
        + monitoring.activity(metrics)
    )


def cutoff(day):
    return dt.datetime.combine(day, dt.time(17), tzinfo=h.TZ)


def coverage(db, day):
    end = cutoff(day)
    return sorted(
        f"{k}/{n}"
        for k, n, created in db.execute("select kind,num,created from work")
        if end - dt.timedelta(days=1) <= h.stamp(created) < end
    )


def corrections(db, first, last):
    notes = []
    for key, raw in db.execute(
        "select k,v from patrol_meta where k like '补录/%' order by k"
    ):
        _, target, origin = key.split("/")
        if first.isoformat() <= target <= last.isoformat():
            items = [
                "Issue #" + x.split("/")[1]
                if x.startswith("issues/")
                else "PR #" + x.split("/")[1]
                for x in json.loads(raw)
            ]
            notes.append(
                f"<p>{esc(origin)}　{esc('、'.join(items))}　已修订历史日报，不重复计入新增。</p>"
            )
    return "<h2>历史补录及更正</h2>" + "".join(notes) if notes else ""


def save_day(db, now):
    day = now.date()
    path = OUT / f"daily-{day}.html"
    items = coverage(db, day)
    scan = v.get(db, "scan")
    html = view(db, "日报", now)
    v.atomic(path, html)
    v.atomic(OUT / "daily.html", html)
    v.put(db, "日报/" + str(day), v.dump({"items": items, "scan": scan}))


def reconcile(db, now):
    import report_views

    scan = v.get(db, "scan")
    if not scan:
        return
    through = h.stamp(scan)
    ledger = dict(
        db.execute("select k,v from patrol_meta where k like '日报/%' order by k")
    )
    if ledger:
        day = dt.date.fromisoformat(max(ledger).split("/")[1]) + dt.timedelta(days=1)
        while cutoff(day) <= min(through, now):
            ledger["日报/" + str(day)] = v.dump({"items": [], "scan": None})
            day += dt.timedelta(days=1)
    for key, raw in ledger.items():
        day = dt.date.fromisoformat(key.split("/")[1])
        end = cutoff(day)
        if through < end:
            continue
        old = json.loads(raw)
        current = coverage(db, day)
        added = sorted(set(current) - set(old["items"]))
        path = OUT / f"daily-{day}.html"
        if not added and old["scan"] and h.stamp(old["scan"]) >= end and path.exists():
            continue
        rows, runs = snapshot(db)
        html = report_views.daily_view(
            db, end, [r for r in rows if r["date"] < end], runs, through
        )
        label = f'<p class="sub">修订于 {now:%Y-%m-%d %H:%M}。新增按原窗口归属，条目当前状态取自补扫时。</p>'
        html = html.replace("<footer>", label + "<footer>")
        v.atomic(path, html)
        if day == now.date() or (
            now < cutoff(now.date()) and day == now.date() - dt.timedelta(days=1)
        ):
            v.atomic(OUT / "daily.html", html)
        if added and not (day == now.date() and now.hour == 17):
            target = max(
                day + dt.timedelta(days=1),
                now.date() if now.hour <= 17 else now.date() + dt.timedelta(days=1),
            )
            note = f"补录/{target}/{day}"
            v.put(
                db,
                note,
                v.dump(sorted(set(json.loads(v.get(db, note) or "[]")) | set(added))),
            )
        v.put(db, key, v.dump({"items": current, "scan": scan}))


def refresh_daily(db, now):
    reconcile(db, now)
    save_day(db, now)
    # Only update a Friday draft the user has not edited or moved.
    if now.weekday() == 4:
        path = OUT / f"weekly-{now:%Y-%m-%d}.eml"
        prior = v.get(db, path.name)
        if not prior and not path.exists():
            write_draft(db, now, path)
            return
        if (
            path.exists()
            and prior
            and hashlib.sha256(path.read_bytes()).hexdigest() == prior
        ):
            write_draft(db, now, path)


def publish(db, now, preview=False):
    suffix = "-preview" if preview else ""
    daily = OUT / f"daily-{now:%Y-%m-%d}{suffix}.html"
    if preview:
        v.atomic(daily, view(db, "日报", now))
    else:
        reconcile(db, now)
        save_day(db, now)
    if now.weekday() != 4 and not preview:
        return
    path = OUT / f"weekly-{now:%Y-%m-%d}{suffix}.eml"
    if not preview and path.exists():
        return
    write_draft(db, now, path)


def write_draft(db, now, path):
    config = BASE / "mail.json"
    mail_config = (
        json.loads(config.read_text())
        if config.exists()
        else {"to": cfg.CFG.get("recipients", [])}
    )
    msg = mail(db, now, mail_config)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(msg.as_bytes())
    tmp.replace(path)
    if "preview" not in path.name:
        v.put(db, path.name, hashlib.sha256(path.read_bytes()).hexdigest())


def main():
    v.setup()
    with locks.acquire(BASE / "digest.lock"):
        db = h.connect()
        v.init(db)
        dashboard(db)
        now = h.now()
        if "--preview" in sys.argv:
            publish(db, now, True)
        elif now.hour >= 17:
            publish(db, now)


if __name__ == "__main__":
    try:
        main()
    except locks.Busy as exc:
        print(v.iso(), "报告任务未启动", exc, file=sys.stderr)
        sys.exit(3)
    except h.sqlite3.Error:
        sys.exit(2)
    except Exception as exc:
        print("报告生成失败", type(exc).__name__, file=sys.stderr)
        sys.exit(3)
