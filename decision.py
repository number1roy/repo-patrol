"""Keep evidence, coverage and code quality separate. A gap can never grant approval."""

VERIFY = "待补验证"
READ = "待补检视"


def resolve(v, verified, manual, fix):
    report = v.get("report", {})
    if v.get("quality") == "修改" or v.get("remedy") == "未解决":
        return fix, "已识别修改项，提交修复并逐条验证" + (
            "，仍有材料未核实" if not v["complete"] else ""
        )
    if not verified:
        return manual, "历史阻塞意见缺少逐条修复证据"
    if v.get("coverage", {}).get("missing"):
        return READ, "需补齐差异并重检，详见文件清单"
    if report.get("missing") and report.get("count", 0) > v.get("coverage", {}).get(
        "total", 0
    ):
        return manual, "报告缺失数超过变更文件数，需核对检视范围"
    if report.get("uncertain") and not report.get("gaps") and not report.get("missing"):
        return manual, "机器人结论未放行，需核实具体意见"
    if not v["complete"] or report.get("gaps") or report.get("missing"):
        return VERIFY, "需补充当前提交的验证材料或完整机器人报告"
    if not report.get("approval") or report.get("risk"):
        return manual, "需核实机器人结论和未决意见"
    return None
