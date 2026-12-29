"""Live queue and editorial daily report. Never contact GitCode while rendering."""

import datetime as dt
import re
from html import escape as e

import hourly as h
import settings as cfg
import patrol as v
import health as monitoring

CSS = """
*{box-sizing:border-box}body{background:#f2f5f8;color:#193147;margin:0;font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}main{max-width:1180px;margin:0 auto;padding:28px 32px 60px}a{color:#086461;text-decoration:none;font-weight:650}a:hover{text-decoration:underline}
header,.bar,.line,.head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}header{font-size:13px;letter-spacing:.05em;margin-bottom:20px}h1,h2,h3,p{margin:0}h1{font-size:30px;line-height:1.35;margin:7px 0}h2{font-size:19px;margin:26px 0 12px}h3{font-size:16px}small,.sub{color:#54697d;font-size:13px}.hero{background:#102c43;color:white;padding:24px 28px;border-radius:14px}.hero .sub{color:#c6d6e4}.hero a{color:#a5efe0}.kicker{font:650 12px/1.5 ui-monospace,monospace;letter-spacing:.08em;color:#8ce7d4}
section,article,.card{border:1px solid #dce5eb;background:white;border-radius:12px;padding:17px 20px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin:14px 0}.card b{font-size:29px;display:block;font-variant-numeric:tabular-nums}.chip{background:#e6eff9;color:#225481;display:inline-block;padding:3px 9px;border-radius:6px;font-size:13px;white-space:nowrap}.red{background:#feeee9;color:#a13920}.green{background:#ddf4ef;color:#006353}.grey{background:#edf1f5;color:#526476}
.row{padding:13px 0;border-bottom:1px solid #e2e9ee;overflow-wrap:anywhere}.row:last-child{border:0}.row:first-child{padding-top:0}.bar{justify-content:flex-start;margin-bottom:15px}input,select,button{color:inherit;background:white;border:1px solid #cad6df;border-radius:7px;padding:9px;font:inherit;font-size:14px}button,summary{cursor:pointer}button{color:#006960}.bar input{flex:1;min-width:180px}details p,details div{margin-top:8px;color:#42576a}.line{align-items:flex-start}.line strong{flex:1;min-width:160px}.queue{display:grid;grid-template-columns:125px 1fr 126px;gap:15px}.queue[hidden]{display:none}summary{font-size:14px;color:#42617c}footer{font-size:13px;color:#50667b;margin-top:28px}article{margin-bottom:10px;border-left:4px solid #07877b}article p{margin:6px 0}article a{margin-right:8px}.risk{border-left-color:#c4593b}.daily{max-width:980px}.daily .hero{background:#fff;border:1px solid #d4e1ea;color:#162f47;border-top:5px solid #08766c}.daily .hero .sub,.daily .kicker{color:#386375}.daily .hero h1{margin:12px 0}.daily section{padding:20px 24px}.daily .hero a{color:#086461}code{font-size:12px}.dot{color:#008774}.clock{font-variant-numeric:tabular-nums}
@media(max-width:650px){main{padding:16px 12px}h1{font-size:23px}.queue{grid-template-columns:1fr;gap:3px}.grid{grid-template-columns:1fr 1fr}.hero,.daily section,section{padding:15px}.bar>*{flex:1}}@media print{main{padding:0}article,.row{break-inside:avoid}header a,button,.bar{display:none}body{background:white}}
"""
JS = """<script>
function checkFreshness(now=Date.now()){
 const el=document.getElementById('freshness'),age=(now-Number(el.dataset.scan))/60000,start=Number(el.dataset.start);
 const warnings=[];
 if(age>120)warnings.push('扫描已超过 2 小时，巡检可能停运');
 else if(age>65)warnings.push('扫描延迟，数据可能已过期');
 if(start && now-start>50*60000)warnings.push('本轮运行超过 50 分钟，请核对执行记录');
 el.textContent=warnings.join(' · ');el.hidden=!warnings.length;
}
checkFreshness();setInterval(()=>checkFreshness(),10000);
document.addEventListener('visibilitychange',()=>checkFreshness());
const form=document.querySelector('.bar'),controls=[...form.querySelectorAll('input,select')],list=[...document.querySelectorAll('.queue')];
function filter(){let n=0;for(const row of list){const show=controls.every(c=>!c.value||(c.name==='q'?row.textContent.toLowerCase().includes(c.value.toLowerCase()):row.dataset[c.name]===c.value));row.hidden=!show;if(show)n++}document.getElementById('count').textContent=n+' 条'}
try{const saved=JSON.parse(sessionStorage.getItem('repoPatrol:'+location.pathname)||'{}');for(const c of controls)if(c.name in saved)c.value=saved[c.name];for(const r of list)if(saved.open?.includes(r.id)&&r.querySelector('details'))r.querySelector('details').open=true}catch{}
form.oninput=filter;form.querySelector('button').onclick=()=>{for(const c of controls)c.value='';filter()};filter();
setInterval(()=>{if(document.hidden||form.contains(document.activeElement))return;try{const state=Object.fromEntries(controls.map(c=>[c.name,c.value]));state.open=list.filter(r=>r.querySelector('details[open]')).map(r=>r.id);sessionStorage.setItem('repoPatrol:'+location.pathname,JSON.stringify(state))}catch{}location.reload()},60000)
</script>"""


def frame(title, body, live):
    nav = (
        '<a href="daily.html">查看最新日报 ↗</a>'
        if live
        else '<a href="index.html">查看实时队列 ↗</a>'
    )
    return f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)} · {cfg.REPO}</title><style>{CSS}</style></head><body><main class="{"live" if live else "daily"}"><header><b>{cfg.REPO}　 /　{e(title)}</b>{nav}</header>{body}</main>{JS if live else ""}</body></html>'


def link(r):
    return f'<a href="{e(r["link"])}">{r["kind"]} #{e(r["n"])}</a>'


def chip(r):
    status = r["status"]
    if status == v.SKIP:
        status = next(
            (
                word
                for key, word in [
                    ("merged or other state: merged", "已合入"),
                    ("state: closed", "已关闭"),
                    ("draft", "草稿"),
                    ("approved", "审批已满足"),
                ]
                if key in r["info"]
            ),
            status,
        )
    color = (
        "red"
        if status in (v.READ, v.VERIFY, v.MANUAL, v.FIX, "待处理")
        else "green"
        if status in (v.READY, "已处理", "已合入")
        else "grey"
        if r["status"] == v.SKIP
        else ""
    )
    return f'<span class="chip {color}">{e(status)}</span>'


def brief(r):
    reason = r["info"]
    if "Command [" in reason:
        return "本地分析程序执行失败，需重新核验"
    if "版本防抖" in reason:
        return "提交已更新，待版本稳定后复检"
    if "closed, merged" in reason:
        return ""
    return reason


def mark(r):
    return " · ".join(
        x
        for x in (r["level"] if r["level"] != "—" else "", r["overdue"], r["remedy"])
        if x
    )


def ordered(rows):
    priority = [
        v.FIX,
        v.READ,
        v.VERIFY,
        v.MANUAL,
        "待处理",
        v.READY,
        v.CI,
        v.WAIT,
        "已处理",
        v.SKIP,
    ]
    return sorted(
        rows,
        key=lambda r: (
            r["status"] in ("已处理", v.SKIP),
            r["level"] not in ("P0", "P1"),
            not bool(r["overdue"]),
            priority.index(r["status"]) if r["status"] in priority else 9,
            -r["date"].timestamp(),
        ),
    )


def live_view(db, now, rows, runs, out, scan):
    pending = [r for r in rows if r["status"] not in (v.SKIP, "已处理")]
    latest = sorted(out.glob("20??-??-??_??-??-??.md"))
    last = latest[-1] if latest else None
    running = last and not any(x[3] == last for x in runs)
    state = (
        "扫描中"
        if running and scan < h.hour_end(now)
        else "巡检中"
        if running
        else "等待下轮"
    )
    if running and last.name[:13] != now.strftime("%Y-%m-%d_%H"):
        state = "上轮未结束"
    if not running and runs and not runs[-1][1]:
        from digest import run_state

        state = "上轮" + run_state(runs[-1][3].read_text())
    if h.hour_end(now) - scan >= dt.timedelta(hours=1) and not running:
        state = "扫描滞后"
    log = f'<a href="{last.name}">本轮记录 ↗</a>' if last else ""
    body = f'<div class="hero"><div class="kicker">LIVE QUEUE　 /　 北京时间</div><div class="line"><h1>{state} · {len(pending)} 项开放工作</h1>{log}</div><div class="sub">数据扫描至 {scan:%m-%d %H:%M}　 ·　 看板生成 {now:%H:%M:%S}　 ·　 下一整点 {h.hour_end(now) + dt.timedelta(hours=1):%H:%M}</div></div>'
    started = (
        dt.datetime.strptime(last.stem, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=h.TZ)
        if running
        else None
    )
    body += monitoring.panel(runs, rows, now, out)
    import json

    legacy = (
        json.loads(v.get(db, "历史跟踪") or "{}")
        if v.OPTIONS.get("include_active_legacy_pr")
        else {}
    )
    watch = [
        (r["n"], r["title"], r["approval_watch"], r["updated"])
        for r in rows
        if r.get("approval_watch")
    ]
    excluded = v.excluded_pulls(db)
    older = [
        (n, d["title"], d["status"], d.get("checked", "待刷新"))
        for n, d in legacy.items()
        if n not in excluded
    ]
    for title, items in [
        ("审批已满足 · 只读跟踪", watch),
        ("起点前活跃 PR · 只读跟踪", older),
    ]:
        if items:
            body += f"<section><h2>{title}（{len(items)}）</h2><p>仅展示平台状态，未据此给出合入建议。</p>"
            for n, label, status, checked in items:
                body += f'<p><a href="{e(v.URL)}pull/{e(n)}">#{e(n)}</a>　{e(label)}　{e(status)}　<small>{e(checked)}</small></p>'
            body += "</section>"
    import skip_pr

    meta = skip_pr.entries(db)
    excluded = sorted(meta, key=int)
    body += f"<section><details><summary>PR 跳过名单（{len(excluded)}）</summary>"
    body += "<p>名单内的 PR 即使更新也不会复检。在当前项目配置下运行 <code>python3.12 -B skip_pr.py menu</code> 管理名单。</p>"
    for num in excluded:
        title = v.get(db, "title/pulls/" + num) or "尚无本地标题"
        title += " · " + meta[num]["reason"] + " · " + (meta[num]["until"] or "永久")
        body += (
            f'<div class="row"><a href="{v.URL}pull/{num}">#{num}</a>　{e(title)}</div>'
        )
    body += "</details></section>"
    body += f'<div role="status" id="freshness" hidden data-scan="{int(scan.timestamp() * 1000)}" data-start="{int(started.timestamp() * 1000) if started else 0}" style="background:#8a2316;color:white;padding:14px;font-weight:bold"></div>'
    body += (
        '<div class="grid">'
        + "".join(
            f'<div class="card"><small>{label}</small><b>{count}</b></div>'
            for label, count in [
                (s, sum(r["status"] == s for r in rows))
                for s in [v.READ, v.VERIFY, v.MANUAL, v.FIX, v.WAIT, v.CI, v.READY]
            ]
            + [("超时待跟进", sum(bool(r["overdue"]) for r in pending))]
        )
        + "</div>"
    )
    events = db.execute(
        "select t,num,status,reason from changes where t>=? order by rowid desc limit 4",
        ((now - dt.timedelta(hours=24)).isoformat(),),
    ).fetchall()
    if events:
        body += (
            "<h2>最近变化</h2><section>"
            + "".join(
                f'<div class="row"><small>{t[5:16].replace("T", " ")}</small>　<a href="{v.URL}pull/{n}">#{n}</a>　{e(status)}　{e(brief({"info": reason}))}</div>'
                for t, n, status, reason in events
            )
            + "</section>"
        )

    def select(k, label, options, default=""):
        return (
            f'<select aria-label="{label}" name="{k}"><option value="">{label}</option>'
            + "".join(
                f"<option {'selected' if x == default else ''}>{e(x)}</option>"
                for x in options
            )
            + "</select>"
        )

    body += (
        '<h2>工作队列</h2><section><div class="bar"><input name="q" placeholder="编号、标题或提交" aria-label="搜索">'
        + select("scope", "全部记录", ["开放", "已处理或跳过"], "开放")
    )
    for k, label in [
        ("kind", "类型"),
        ("status", "状态"),
        ("level", "级别"),
        ("date", "创建日期"),
    ]:
        body += select(
            k,
            label,
            sorted(
                {str(r["date"].date()) if k == "date" else r[k] for r in rows},
                reverse=k == "date",
            ),
        )
    body += '<button>重置</button><span id="count"></span></div>'
    for r in ordered(rows):
        scope = "已处理或跳过" if r["status"] in ("已处理", v.SKIP) else "开放"
        attrs = " ".join(
            f'data-{k}="{e(str(value))}"'
            for k, value in dict(
                scope=scope,
                date=r["date"].date(),
                kind=r["kind"],
                level=r["level"],
                status=r["status"],
            ).items()
        )
        note = e(brief(r))
        if r["summary"]:
            note = f"<details><summary>{note or '查看依据'}</summary><p>{e(r['summary'])}</p></details>"
        body += f'<div class="row queue" id="{r["kind"]}{r["n"]}" {attrs}><div>{link(r)}<br><code>{e(r["sha"])}</code></div><div><strong>{e(r["title"])}</strong><div class="sub">{note}</div></div><div>{chip(r)}<br><small>{e(mark(r))}</small></div></div>'
    body += "</section><footer>页面每分钟重新读取本机看板。整点拉取 GitCode，巡检中逐项更新。筛选时暂停刷新。</footer>"
    return frame("实时看板", body, True)


def daily_view(db, now, rows, runs, scan):
    zero = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = min(zero + dt.timedelta(hours=17), h.hour_end(now))
    start = end.replace(hour=17) - dt.timedelta(days=1)
    today = [r for r in rows if zero <= r["date"] < end]
    late = [r for r in rows if start <= r["date"] < zero]
    pr = [r for r in today if r["kind"] == "PR"]
    issues = [r for r in today if r["kind"] == "Issue"]
    rounds = [r for r in runs if zero <= r[0] < end + dt.timedelta(hours=1)]
    from digest import health, corrections

    stamp = (
        "已扫描到截止整点"
        if scan >= end
        else f"数据仅扫描至 {scan:%m-%d %H:%M}，剩余时段待补"
    )
    if not any(h.hour_end(t) == end for t, *_ in rounds):
        stamp += " · 截止轮次尚未完成"
    missing = [
        f"{i:02}:00"
        for i in range(end.hour)
        if not any(t.hour == i for t, *_ in rounds)
    ]
    if missing:
        stamp += " · 缺报告 " + "、".join(missing)
    body = f'<div class="hero"><div class="kicker">{now:%Y.%m.%d}　 /　 北京时间</div><h1>今天新增 {len(pr)} 个 PR、{len(issues)} 个 Issue</h1><p>当日统计　00:00 至 {end:%H:%M}　 ·　 昨晚补录 {len(late)} 项　 ·　 两段共 {len(today) + len(late)} 项</p><p class="sub">{stamp}　 ·　 {now:%H:%M} 更新</p></div>'

    body += (
        health(rounds, zero, end)
        + corrections(db, zero.date(), zero.date())
        + monitoring.skip_counts(rows, zero, end)
    )

    def entry(r):
        title = r["title"] if r["title"] not in ("dev", "main") else ""
        note = brief(r)
        if r["details"]:
            note = "；".join(
                x["text"].splitlines()[0].replace("**", "").split(" · ")[-1]
                for x in r["details"][:3]
                if x["text"]
            )
        elif r["summary"] and r["status"] == v.FIX:
            note = r["summary"][:170]
        old = r.get("previous")
        if old and old[3] >= zero and old[0] != r["sha"] and r["status"] != v.SKIP:
            note += f"。上一版 {old[0]} 的意见需对照新代码复核。"
        return f'<div class="row"><div class="line"><small>{r["date"]:%H:%M}</small>{link(r)}<strong>{e(title)}</strong>{chip(r)}</div><p class="sub">{e(note)}</p></div>'

    def group(rs):
        return (
            "<section>"
            + (
                "".join(entry(r) for r in sorted(rs, key=lambda r: r["date"]))
                or "该时段没有新增条目。"
            )
            + "</section>"
        )

    resolved = sum(r["status"] == "已处理" for r in issues)
    merged = sum("state: merged" in r["info"] for r in pr)
    body += (
        f"<h2>今天完成与待办</h2><p>当日新增中，{resolved} 个 Issue 已处理，{merged} 个 PR 已合入，{sum(r['status'] not in (v.SKIP, v.READY) for r in pr)} 个 PR 仍需跟进。</p>"
        + group(today)
    )
    triggered = [
        r
        for r in rows
        if any(
            zero <= h.stamp(a["at"]) < now
            for rev in r["versions"].values()
            for a in rev.get("attempts", [])
        )
    ]
    reviewed = [
        r
        for r in rows
        if (r["previous"] and zero <= r["previous"][3] < now)
        or any(
            x.get("assessed") and zero <= h.stamp(x["assessed"]) < now
            for x in r["versions"].values()
        )
    ]
    body += f'<p class="sub">今天截至 {now:%H:%M}，{len(triggered)} 个 PR 有触发记录，{len(reviewed)} 个 PR 有检视结果或复核记录。按编号去重，含历史 PR，旧版结果不代表新提交已通过。</p>'
    body += monitoring.summary(rows, zero, end, rounds)
    body += "<h2>下一步优先推进</h2>"
    active = ordered([r for r in rows if r["status"] not in ("已处理", v.SKIP)])

    def action(r):
        info = r["info"]
        if r["status"] == v.READ:
            return (
                "巡检维护者 · 下轮",
                "补齐未覆盖文件",
                "检查基线和当前提交的差异清单。可续检的批次自动恢复，缺失材料需补交。",
            )
        if r["status"] == v.VERIFY:
            return (
                "提交者 · 下一版",
                "补充验证依据",
                "补交与当前提交绑定的测试结果、原始记录或完整检视报告。",
            )
        if (
            "复核失败" in info
            or "执行失败" in info
            or "分析失败" in info
            or "退出异常" in info
        ):
            return (
                "巡检维护者 · 下轮前",
                "恢复本机复核",
                "检查运行目录和 CLI，重新核对报告。验证通过前不要结束跟踪。",
            )
        if r["status"] == v.MANUAL and (
            "超时" in info or "重试一次" in info or "回执" in info
        ):
            return (
                "值班人 · 今天",
                "人工核对触发回执",
                "检查机器人任务记录及提交版本。核实前不要再次留言。",
            )
        if r["status"] == v.MANUAL:
            return (
                "检视人 · 今天",
                "补齐检视证据",
                "核对缺失文件、行级意见和当前提交。材料齐全后重新判定。",
            )
        if r["status"] == v.FIX:
            return (
                "提交者 · 下一版",
                "修复阻塞问题",
                "补交针对当前提交的回归结果，并逐条确认历史意见。",
            )
        if r["status"] == v.CI:
            return (
                "流水线负责人 · 下轮",
                "确认主 CI 结果",
                "失败时先排查失败步骤，成功后复核合入条件。",
            )
        if r["status"] == v.READY:
            return (
                "维护者 · 今天",
                "确认合入窗口",
                "复核最新版本、审批和冲突，再决定是否合入。",
            )
        if r["kind"] == "Issue":
            return (
                "值班人 · 下轮",
                "补齐 Issue 处理",
                "先核对已写入的标签及回复，再补缺失项。",
            )
        if r["status"] == v.WAIT and ("待回读" in info or "已触发" in info):
            return (
                "巡检任务 · 下轮",
                "核实机器人回执",
                "满十分钟后读取评论并验证版本。超时只允许重试一次。",
            )
        if r["overdue"]:
            return (
                "值班人 · 下轮",
                "跟进超时检视",
                "核对触发回执和当前提交。达到重试上限后转人工，避免重复留言。",
            )
        return (
            "巡检任务 · 下一整点",
            "复检更新的提交",
            "核对当前版本的机器人结果，版本稳定且未触发时再发起检视。",
        )

    def focus(r):
        if r["details"]:
            lines = [
                x["text"].splitlines()[0].replace("**", "")
                for x in r["details"]
                if x["text"]
            ]
            if lines:
                return min(
                    lines,
                    key=lambda line: next(
                        (i for i in range(4) if "P" + str(i) in line), 9
                    ),
                ).split(" · ", 1)[-1][:140]
        if r["status"] in (v.FIX, v.READ, v.VERIFY, v.MANUAL) and r["summary"]:
            selected = re.search(r"P[0-3][：:][^。\n]+", r["summary"])
            if selected:
                return selected[0][:140]
        return brief(r)

    groups = {}
    for r in active:
        groups.setdefault(action(r), []).append(r)
    for (owner, title, why), items in groups.items():
        risk = any(
            x["level"] in ("P0", "P1")
            or x["status"] in (v.READ, v.VERIFY, v.MANUAL, v.FIX)
            for x in items
        )
        body += (
            f'<article class="{"risk" if risk else ""}"><div class="head"><h3>{title} · {len(items)} 项</h3><small>{owner}</small></div><p>{why}</p>'
            + "".join(link(r) for r in items)
            + "".join(
                f'<div class="sub">#{r["n"]}　{e(focus(r))}</div>'
                for r in items
                if r["status"] in (v.FIX, v.READ, v.VERIFY, v.MANUAL) and focus(r)
            )
            + "</article>"
        )
    if not groups:
        body += "<p>当前没有未完成的工作。</p>"
    body += f"<h2>上次日报之后 · {start:%m 月 %d 日} 17:00 至午夜</h2>" + group(late)
    body += f"<footer>完整新增窗口为 {start:%m-%d %H:%M} 至 {end:%m-%d %H:%M}，包含起点、不含终点。按创建时间去重，昨晚补录不计入今日新增。推进计划含跨日未完成项，责任角色和时间为建议。今日 17:00 后的新增进入明日补录。</footer>"
    return frame("巡检日报", body, False)


def render(db, scope, now, rows, runs, out):
    raw = v.get(db, "scan")
    scan = h.stamp(raw) if raw else h.hour_end(runs[-1][0]) if runs else h.START
    if scope == "日报":
        return daily_view(db, now, rows, runs, scan)
    return live_view(db, now, rows, runs, out, scan)
