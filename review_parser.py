"""Extract independent attributes from the signed, version-matched report."""

import re
import settings as cfg


def parse(body):
    text = body.split("<!--")[0].strip()
    count = sum(map(int, re.findall(r"(\d+)\s*个文件(?:未能|无法|未)读取", text)))
    missing = bool(
        count
        or re.search(
            r"未能读取|无法读取|未读取|未获取到|差异.{0,5}截断|truncated|partial review|(?:实现|代码|文件).{0,8}(?:缺失|未包含)|缺少.{0,16}(?:实现|代码)",
            text,
            re.I,
        )
    )
    gaps = [
        s.strip(" -*")
        for s in text.splitlines()
        if re.search(
            r"未覆盖|缺少|缺失|未提供|无法核验|未验证|不充分|待补|不足|未展示", s
        )
    ]
    risk = [
        s.strip(" -*")
        for s in text.splitlines()
        if re.search(r"\bP[012]\b|建议修改|仍存在|未解决", s)
    ]
    invalid = bool(
        re.search(r"仅受理|未完成检视|检视失败|incomplete", text, re.I)
    ) or not re.search("综合|建议|五维评分|扣分原因|整体意见|需人工确认|P[012]", text)
    uncertain = bool(re.search("暂不评分|待核实|需人工确认|暂缓合入|不建议合入", text))
    approval = bool(re.search(r"(?m)^\**建议合入\**\s*$", text)) and not (
        invalid or missing or uncertain or gaps or risk
    )
    return dict(
        invalid=invalid,
        missing=missing,
        count=count,
        gaps=gaps,
        risk=risk,
        uncertain=uncertain,
        approval=approval,
        score=(re.findall(r"\b\d{1,3}/100\b", text) or [""])[0],
    )


def relevant(notes):
    # Only suppress exact acknowledgements and known approval table updates.
    return [
        c
        for c in notes
        if not re.fullmatch(
            r"(?i)\s*(?:谢谢|感谢|收到|thanks|thank you|👍|/lgtm|/approve)[!！。 ]*",
            c["body"],
        )
        and not (
            (c.get("user") or {}).get("login")
            == cfg.CFG.get("approval_bot", "__disabled__")
            and "Module Approval Details" in c["body"]
        )
    ]


def size(files, lines=0):
    return (
        "超大型"
        if files > 500 or lines > 50000
        else "大型"
        if files > 100 or lines > 10000
        else "中型"
        if files > 20 or lines > 2000
        else "小型"
    )
