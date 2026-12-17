"""Small deterministic grammar shared by offline answers and report collection."""

from dataclasses import dataclass
import math
import re


class ClarifyQuery(ValueError):
    """The question cannot be represented by a single supported query scope."""


_ACTIVITY = re.compile(r"(?<![a-z0-9])(?:IC50|EC50|AC50|GI50|LC50|ED50|Ki|KD)(?![a-z0-9])", re.I)
_SOURCE = re.compile(r"(?:数据来源|来源|来自|source)\s*(?:为|是|于|=|[:：])?\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", re.I)
_CEILING = re.compile(r"(?:不超过|不高于|小于等于|至多|≤|<=)\s*(\d+(?:\.\d+)?)\s*nM(?![a-z0-9])", re.I)
_UNHANDLED = re.compile(
    r"精确|[=<>≤≥≠]|超过|以上|以下|以内|低于|小于|大于|等于|高于|至少|阈值|范围为|排除|不含|"
    r"\d\s*(?:[μµunpm]M|纳摩尔)|活性类型|来源(?:为|于|是)|来自|source\s*[=:]|[A-Z]{2,}\d+"
)
_SUBJECT_END = re.compile(r"的|有哪些|有什么|有何|共有|有几|有多少|包含|涉及|共同|成分|靶点|化合物|数据|来源|活性")
_FILTER_HELP = "请明确单一来源、活性类型和筛选条件。数值筛选仅支持标准化精确值的 nM 上限，例如 IC50 精确值不超过 20 nM。"


@dataclass(frozen=True)
class QueryIntent:
    subject: str
    compounds: bool
    targets: bool
    comparison: bool
    summary: bool
    source: str = ""
    activity_type: str = ""
    max_exact_value_nm: float | None = None

    def target_filters(self) -> dict:
        return {key: value for key, value in (
            ("source", self.source), ("activity_type", self.activity_type),
            ("max_exact_value_nm", self.max_exact_value_nm),
        ) if value is not None and value != ""}


def parse_question(question: str) -> QueryIntent:
    subject = _SUBJECT_END.split(question, maxsplit=1)[0]
    subject = re.sub(r"^(?:(?:请问|请|查询|检索|比较|对比|关于)\s*)+", "", subject).strip(" ？?，,")
    compounds = bool(re.search(r"成分|化合物|compound|ingredient", question, re.I))
    targets = bool(re.search(r"靶点|target", question, re.I))
    comparison = bool(re.search(r"共同|交集|对比|比较|相同|共有的|common|compare", question, re.I))
    if targets and re.search(r"共同(?!成分|化合物)|交集|相同|共有的|common\s+targets?", question, re.I):
        raise ClarifyQuery("暂不支持共同靶点求交。可分别查询每味药材的靶点，或明确查询共同成分。")
    if not (targets or compounds) and re.search(r"来源|溯源", question):
        raise ClarifyQuery("请指定需要核对来源的关系，例如药材与成分，或成分与靶点。")

    sources = _SOURCE.findall(question)
    remaining = _SOURCE.sub("", question)
    activities = _ACTIVITY.findall(remaining)
    ceilings = _CEILING.findall(remaining)
    if len(sources) > 1 or len(activities) > 1 or len(ceilings) > 1:
        raise ClarifyQuery(_FILTER_HELP)
    source = sources[0] if sources else ""
    activity = activities[0].upper() if activities else ""
    if activity == "KI":
        activity = "Ki"
    ceiling = float(ceilings[0]) if ceilings else None
    if ceiling is not None and (not activity or not math.isfinite(ceiling) or ceiling <= 0):
        raise ClarifyQuery(_FILTER_HELP)
    if len(source) > 100 or ((source or activity or ceilings) and not targets):
        raise ClarifyQuery(_FILTER_HELP)
    if targets:
        if (source or activity or ceiling) and re.search(r"非|除了?|排除|不含|不是|或|[|/]", question):
            raise ClarifyQuery(_FILTER_HELP)
        remaining = _CEILING.sub("", _ACTIVITY.sub("", remaining))
        if activity:
            remaining = re.sub(r"活性类型\s*(?:为|是|[:：=])?", "", remaining)
        if ceilings:
            remaining = remaining.replace("精确值", "").replace("精确", "")
        remaining = re.sub(r"[HCT]\d{7}", "", remaining, flags=re.I)
        if _UNHANDLED.search(remaining):
            raise ClarifyQuery(_FILTER_HELP)
        if "路径" in question and (activity or ceiling or source):
            raise ClarifyQuery("暂不支持按筛选条件统计路径数。请改为查询不同靶点数或去重关联数。")
    summary = targets and "路径" not in question and bool(
        source or activity or re.search(r"不同|去重|几个|多少个|靶点数", question)
    )
    return QueryIntent(subject, compounds, targets, comparison, summary, source, activity, ceiling)


def describe_targets(herb: str, result: dict, filters: dict) -> str:
    """Use the units and definitions of the aggregation receipt in both answers."""
    scope = [herb]
    if filters.get("source"):
        scope.append(f"来源 {filters['source']}")
    if filters.get("activity_type"):
        scope.append(f"活性类型 {filters['activity_type']}")
    if filters.get("max_exact_value_nm") is not None:
        scope.append(f"仅标准化精确值不超过 {filters['max_exact_value_nm']:g} nM")
    text = ("，".join(scope) + f"，去重后涉及 {result['distinct_targets']} 个靶点，"
            f"共 {result['total']} 条成分—靶点关联，有记录的来源 {result['distinct_sources']} 个。")
    names = "、".join(f"{row['id']} {row.get('name') or ''}"[:140] for row in result["items"])
    return text + (f"本页靶点包括 {names}。" if names else "")
