"""Strict CLI response contracts and conservative cross-batch aggregation."""

import json
import re
import settings as cfg


def obj(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def choices(*values):
    return {"type": "string", "enum": list(values)}


def array(item):
    return {"type": "array", "items": item}


TEXT = {"type": "string"}
ISSUE = obj(tag=TEXT)
REVIEW = obj(
    质量=choices("通过", "修改", "人工"),
    依据=TEXT,
    完整={"type": "boolean"},
    历史整改=choices("已验证", "待核实", "未解决", "无"),
    逐条整改=array(
        obj(编号=TEXT, 状态=choices("已验证", "待核实", "未解决"), 证据=TEXT)
    ),
    必要证据=array(TEXT),
    建议材料=array(TEXT),
    上下文缺失=array(TEXT),
)
TASK = f"""逐批检视当前提交的差异、讨论与历史问题，关注{cfg.CFG.get("focus", "精度及溢出、跨流生命周期、显存、测试有效性和流水线")}。输入为提交、标题、机器人报告、历史问题、批次、可选只读上下文。只评判本批材料，禁止猜测执行结果。依据需列具体位置、风险、优先级和待办。发现确定缺陷即判修改。完整表示已核对本批代码及必需验证，不因可选建议判不完整。分别列出必要证据（影响结论的验证）、上下文缺失（无法核对的代码或调用关系）、建议材料（可选改进）。各类材料为空时使用空数组，不输出“无”或占位文字。不要求无关硬件测试，不把其他批次可能包含的代码当作提交缺失。逐条整改使用历史问题的完整编号，已验证要有当前版本具体证据；无法确认标待核实，没有历史问题则返回空数组及无。"""


class Invalid(ValueError):
    def __init__(self, field, reason):
        self.field = field
        self.reason = reason
        super().__init__(f"分析格式错误 {field} {reason}")


def check(value, schema, path="$"):
    kind = schema["type"]
    if (
        type(value)
        is not {"object": dict, "array": list, "string": str, "boolean": bool}[kind]
    ):
        raise Invalid(path, "类型应为" + kind)
    if kind == "object":
        for name, spec in schema["properties"].items():
            if name not in value:
                raise Invalid(path + "." + name, "缺字段")
            check(value[name], spec, path + "." + name)
        if len(value) != len(schema["properties"]):
            raise Invalid(path, "额外字段")
    if kind == "array":
        for i, item in enumerate(value):
            check(item, schema["items"], f"{path}[{i}]")
    if kind == "string":
        if "enum" in schema and value not in schema["enum"]:
            raise Invalid(path, "枚举无效")
        if not value.strip() and not path.endswith(".证据"):
            raise Invalid(path, "空字符串")


def decode(text, schema, history):
    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise Invalid("$", "重复键")
        return result

    try:
        out = json.loads(text, object_pairs_hook=unique)
    except json.JSONDecodeError as exc:
        raise Invalid("$", f"JSON 行{exc.lineno}列{exc.colno}") from None
    check(out, schema)
    if schema == ISSUE:
        return out
    fixes = {}
    for i, entry in enumerate(out["逐条整改"]):
        key = entry["编号"]
        if key not in history or key in fixes:
            raise Invalid(f"逐条整改[{i}].编号", "未知或重复")
        if entry["状态"] == "已验证" and not entry["证据"].strip():
            raise Invalid(f"逐条整改[{i}].证据", "缺少验证依据")
        fixes[key] = {"状态": entry["状态"], "证据": entry["证据"]}
    if fixes.keys() != history.keys():
        raise Invalid("逐条整改", "遗漏历史编号")
    out["逐条整改"] = fixes
    return out


def prepare(data):
    # Keep full identifiers in persistent records. Short aliases avoid copying
    # long SHAs hundreds of times in the model response.
    aliases = {f"R{i + 1}": key for i, key in enumerate(data[3])}
    request = list(data)
    request[3] = {alias: data[3][key] for alias, key in aliases.items()}
    schema = REVIEW
    if aliases and len(aliases) <= 200:
        schema = json.loads(json.dumps(REVIEW))
        schema["properties"]["逐条整改"]["items"]["properties"]["编号"] = choices(
            *aliases
        )
    return request, schema, aliases


def canonical(text):
    # Preserve paths, commands and quoted arguments exactly.
    text = text.strip().rstrip("。")
    # Only collapse spacing in plain Chinese prose.
    if re.fullmatch(r"[一-鿿 ，。！？、]+", text):
        return re.sub(" +", " ", text)
    return text


def provenance(parsed, results, checks, sha, coverage, aggregate):
    items = []

    def record(source, text, group, batch=None, state="待补充"):
        key = canonical(text)
        category = next(
            (
                name
                for name, pattern in [
                    ("上下文", "源码|上下文|调用链|完整实现"),
                    ("性能", "性能|耗时|吞吐|延迟"),
                    ("测试", "测试|回归|用例|实测"),
                ]
                if re.search(pattern, text)
            ),
            "正确性",
        )
        items.append(
            dict(
                source=source,
                text=text,
                group=group,
                batch=batch,
                sha=sha,
                category="上下文" if group == "上下文缺失" else category,
                blocking=group != "建议材料" and state != "已验证",
                state=state,
                automatic=group == "上下文缺失"
                and batch in coverage.get("pending_batches", []),
            )
        )
        return key

    original = set()
    local = set()
    for gap in parsed["gaps"]:
        original.add(
            record(
                "原始报告",
                gap,
                "上下文缺失"
                if re.search("源码|上下文|完整代码|完整实现|调用链", gap)
                else "必要证据",
            )
        )
    for text in parsed.get("advice", []):
        record("原始报告", text, "建议材料", state="可选")
    for batch, r in enumerate(results, 1):
        for group in ("上下文缺失", "必要证据", "建议材料", "待补证据"):
            for text in r.get(group, []):
                key = record(
                    "本机复核",
                    text,
                    group,
                    batch,
                    "可选" if group == "建议材料" else "待补充",
                )
                if group != "建议材料":
                    local.add(key)
    for ref, fix in checks.items():
        record(
            "历史整改", ref + " " + fix.get("text", ""), "历史整改", state=fix["status"]
        )
    reasons = []
    for flag, label in [
        (parsed.get("missing"), "报告未覆盖"),
        (parsed.get("uncertain"), "报告结论不确定"),
        (not aggregate["code_reviewed"], "代码未覆盖"),
        (aggregate["conflicts"], "整改冲突"),
        (not all(r["完整"] for r in results), "批次未核实"),
        (original, "原始报告缺口"),
        (local, "本机材料缺口"),
    ]:
        if flag:
            reasons.append(label)
    stats = {
        "报告缺口": int(bool(original or parsed.get("missing"))),
        "本机新增缺口": int(bool(local - original)),
        "新增阻塞项": len(local - original),
        "报告放行但本机未通过": int(
            bool(parsed.get("approval"))
            and (
                not aggregate["complete"]
                or aggregate["quality"] != "通过"
                or any(i["blocking"] for i in items)
            )
        ),
        "必要证据无缺口": int(not aggregate["materials"]["必要证据"]),
        "补读尝试": coverage.get("context_attempts", 0),
        "补读成功": coverage.get("context_success", 0),
    }
    return dict(evidence_items=items, evidence_stats=stats, incomplete_reasons=reasons)


def combine(parsed, results, coverage):
    # A suggestion cannot cancel a required item; no model vote overrides a blocker.
    groups = {"必要证据": {}, "上下文缺失": {}, "建议材料": {}}

    def add(group, text):
        key = canonical(text)
        if not key:
            key = text
        groups[group].setdefault(key, text.strip())

    for gap in parsed["gaps"]:
        add(
            "上下文缺失"
            if re.search("源码|上下文|完整代码|完整实现|调用链", gap)
            else "必要证据",
            gap,
        )
    for text in parsed.get("advice", []):
        add("建议材料", text)
    for result in results:
        for group in groups:
            for text in result.get(group, []):
                add(group, text)
        for text in result.get("待补证据", []):
            add("必要证据", text)
    seen = set()
    for name, values in groups.items():
        groups[name] = [text for k, text in values.items() if k not in seen]
        seen.update(values)
    gaps = groups["必要证据"] + groups["上下文缺失"]
    code = bool(
        coverage["total"]
        and not coverage["missing"]
        and coverage["finished"] == coverage["batches"]
        and len(coverage["analyzed"]) == coverage["total"]
    )
    complete = (
        code
        and not gaps
        and not parsed["missing"]
        and not parsed["uncertain"]
        and all(x["完整"] for x in results)
    )
    conflicts = []
    refs = {key for r in results for key in r.get("逐条整改", {})}
    for ref in sorted(refs):
        states = {r.get("逐条整改", {}).get(ref, {}).get("状态") for r in results}
        if "已验证" in states and "未解决" in states:
            conflicts.append(ref)
    if conflicts:
        complete = False
    quality = max(
        (r["质量"] for r in results), key=["通过", "人工", "修改"].index, default="人工"
    )
    if not code and quality == "通过":
        quality = "人工"
    summary = " / ".join(dict.fromkeys(r["依据"].strip() for r in results))
    return dict(
        code_reviewed=code,
        complete=complete,
        quality=quality,
        gaps=gaps,
        materials=groups,
        conflicts=conflicts,
        summary=summary,
        validation="充分" if complete else "待核实",
    )
