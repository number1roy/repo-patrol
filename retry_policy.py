"""Retry technical failures only. A change in evidence resets the budget."""

import subprocess
import hourly as h


def classify(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return "分析超时" if exc.cmd and "codex" in str(exc.cmd) else "接口超时"
    if isinstance(exc, subprocess.CalledProcessError):
        return "分析程序异常"
    if isinstance(exc, ValueError):
        return (
            "分析格式错误"
            if "格式" in str(exc) or type(exc).__name__ == "JSONDecodeError"
            else "差异核对失败"
        )
    if isinstance(exc, RuntimeError) and ("HTTP" in str(exc) or "CLI" in str(exc)):
        return "接口异常"
    return "本地执行异常"


def failure(v, exc, now):
    v.setdefault("first_failure", now.isoformat())
    v["fault"] = getattr(exc, "detail", dict(stage="本地复核", code=classify(exc)))

    v.update(
        last_failure=now.isoformat(),
        failure=classify(exc),
        failures=v.get("failures", 0) + 1,
    )
    if v["fault"].get("code") == "COMPARE_TRUNCATED":
        v.pop("retry_after", None)
        v["failure"] = "接口清单截断"
        return "Compare 截断，等待本地 Git 对象、材料更新或人工重试"
    if v["failures"] >= 2:
        v.pop("retry_after", None)
        return "连续失败两次，等待材料更新或人工确认 · " + v["failure"]
    v["retry_after"] = (now + h.timedelta(minutes=30)).isoformat()
    return "本地复核失败，30 分钟后重试 · " + v["failure"]


def reset(v):
    for k in (
        "git_probe",
        "failure",
        "first_failure",
        "fault",
        "evidence_items",
        "evidence_stats",
        "incomplete_reasons",
        "gate_version",
        "last_failure",
        "retry_after",
        "analysis_runs",
        "deferrals",
        "stalled",
        "deferred_since",
        "failures",
        "assessed",
        "quality",
        "summary",
        "blocking_version",
        "blocking_summaries",
        "fixes",
        "remedy",
        "coverage",
        "code_reviewed",
        "materials",
        "conflicts",
        "gaps",
        "settled",
        "report",
        "complete",
        "execution",
        "validation",
        "findings",
        "gate",
        "ci",
    ):
        v.pop(k, None)
