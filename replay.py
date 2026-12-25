"""Offline v2.1 snapshot replay. Does not contact GitCode, run a model or update the queue."""

from html import escape
import json
from pathlib import Path
import sqlite3
import sys

import decision
import patrol as v
import review_parser
import report_views


def classify(d):
    saved = d["versions"][d["sha"]]
    text = saved.get("summary", "")
    if saved.get("analysis_runs") and saved.get("assessed"):
        status, why = decision.resolve(
            saved,
            v.fixes_verified(v.blockers(d, d["sha"]), saved, d["sha"]),
            v.MANUAL,
            v.FIX,
        ) or (v.MANUAL, "等待重新检查门禁")
        return "本地分析摘要", status, why, text
    parsed = review_parser.parse(text)
    details = []
    if parsed["score"]:
        details.append("评分 " + parsed["score"])
    if parsed["risk"]:
        details.append("保留风险意见 " + str(len(parsed["risk"])) + " 行")
    if parsed["gaps"]:
        details.append("证据缺口 " + str(len(parsed["gaps"])) + " 行")
    if parsed["count"]:
        details.append("报告未读 " + str(parsed["count"]) + " 个文件")
    route = (
        "人工核实"
        if parsed["invalid"]
        else "超大变更队列"
        if parsed["count"] > 500
        else "补读及复核"
        if parsed["missing"]
        else "核对验证材料"
    )
    return "机器人报告", route, " · ".join(details), text


def replay(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        items = {}
        for n, raw in db.execute(
            "select num,data from work where kind='pulls' order by num desc"
        ):
            d = json.loads(raw)
            if d.get("status") == v.MANUAL and d.get("sha") in d.get("versions", {}):
                items[n] = classify(d)
        return items
    finally:
        db.close()


def render(items):
    body = f'<div class="hero"><h1>V2.2 离线回放 · {len(items)} 个 PR</h1><p>只验证历史文本解析及分流，不代表已补读文件、重跑模型或完成线上复核。不会写入巡检队列。</p></div>'
    for n, (source, status, why, summary) in items.items():
        body += f'<section><h2>#{escape(n)}　{escape(status)}</h2><p>{escape(source)} · {escape(why)}</p><details><summary>历史依据</summary><p style="white-space:pre-wrap">{escape(summary)}</p></details></section>'
    return report_views.frame("离线回放", body, False)


if __name__ == "__main__":
    items = replay(sys.argv[1])
    for n, result in items.items():
        print(n, *result[:2])
    v.atomic(v.OUT / "replay-v22.html", render(items))
