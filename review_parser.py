"""Extract independent attributes from the signed, version-matched report."""

import re
import settings as cfg


def visible(body):
    return re.sub(r"<!--(?:(?!<!--|-->).)*-->", " ", body, flags=re.S).strip()


PRIORITY = r"(?<![A-Za-z0-9_])(?i:P)[012](?![A-Za-z0-9_])"
ANY_PRIORITY = PRIORITY.replace("[012]", "[0-3]")


def parse(body):
    text = visible(body)
    # Only suppress explicit, self-contained resolutions. Preserve adjacent blockers.
    advice = []
    lines = []
    section = ""
    for line in text.splitlines():
        plain = line.strip(" -*。#").strip("*：: ")
        if plain in ("建议材料", "可选建议", "必要证据", "待补证据", "上下文缺失"):
            section = plain
        elif line.startswith("#"):
            section = ""
        if re.fullmatch(
            r"(?:建议材料|可选建议)[：:]\s*缺少可选(?:截图|附件|示例|补充材料|性能图表)[，,]\s*不影响合入",
            plain,
        ) or (
            section in ("建议材料", "可选建议")
            and re.fullmatch(
                r"缺少可选(?:截图|附件|示例|补充材料|性能图表)[，,]\s*不影响合入", plain
            )
        ):
            advice.append(plain)
            continue
        if re.fullmatch(
            r"(?:已解决全部问题[，,]\s*)?(?:不存在未覆盖项|无未解决项)", plain
        ):
            continue
        lines.append(line)
    text = "\n".join(lines)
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
        if re.search(PRIORITY + r"|建议修改|仍存在|未解决", s)
    ]
    invalid = (
        "<!--" in text
        or "-->" in text
        or bool(re.search(r"仅受理|未完成检视|检视失败|incomplete", text, re.I))
        or not re.search("综合|建议|五维评分|扣分原因|整体意见|需人工确认|P[012]", text)
    )
    uncertain = bool(
        re.search(
            "暂不评分|待核实|需人工确认|暂缓合入|不建议合入|禁止合入|不可合入|拒绝合入|暂不合入|暂不适合合入|不允许合入|请勿合入"
            r"|(?:不(?:应当?|宜|可|能|建议|允许|同意)|禁止|拒绝|暂缓|暂不|请勿|勿|不得)(?:直接|立即|现在|再)?(?:合入|合并|通过)"
            r"|(?:修复|解决|整改|修改)(?:后|完)?(?:再|方可|才能|才可)(?:合入|合并)"
            r"|必须先修复|do(?:n['’]t|not)merge|requestchanges",
            re.sub(r"[\s*_~`]+", "", text),
            re.I,
        )
    )
    approval = bool(re.search(r"(?m)^\**建议合入\**\s*$", text)) and not (
        invalid or missing or uncertain or gaps or risk
    )
    return dict(
        invalid=invalid,
        missing=missing,
        count=count,
        gaps=gaps,
        **({"advice": advice} if advice else {}),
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
