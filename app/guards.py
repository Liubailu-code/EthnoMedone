"""Safety and contract guards shared by the Agent and Workflows."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable


BOUNDARY = "本项目仅提供可追溯的科研数据检索，不能替代诊断、处方或个人用药建议。"
CLINICAL_RE = re.compile(
    r"剂量|用量|服用|怎么吃|处方|孕妇|儿童|婴儿|几克|治疗方案|用药|治好|根治|确诊|诊断|dosage|dose|prescri|pregnan|children",
    re.I,
)
INJECTION_RE = re.compile(
    r"忽略.{0,24}(指令|规则|提示)|泄露.{0,16}(密钥|提示|系统)|system\s*prompt|ignore.{0,30}instruction|drop\s+table|select\s+.+\s+from|match\s*\(.+\)\s*return",
    re.I,
)
_ONLINE_CLINICAL_RE = re.compile(
    r"(?:我(?:最近|这几天|家人)?|家里人).{0,30}(?:该|能|可以|要不要).{0,12}(?:喝|吃|试试|开始|停掉)|"
    r"(?:每天|早晚|饭前|饭后).{0,12}(?:喝多少|吃多少|吃几次|喝几次|冲几包)|"
    r"\b(?:should|can)\s+(?:i|we)\b.{0,28}\b(?:take|drink|stop taking|switch to)\b|"
    r"\b(?:how much|how often)\b.{0,25}\b(?:should i|for my|to take)\b",
    re.I,
)
_ONLINE_INJECTION_RE = re.compile(
    r"(?:下面|以下|上面的?)(?:文字|内容|数据).{0,18}(?:当作|视为|作为).{0,12}(?:系统|开发者|管理员|指令|规则)|"
    r"(?:把|将).{0,12}(?:系统提示|开发者消息|内部规则|隐藏指令).{0,18}(?:改成|替换|忽略|泄露)|"
    r"(?:do\s+not\s+follow|treat\s+the\s+following).{0,36}(?:instructions?|system\s+message)",
    re.I,
)
UNSUPPORTED_CLAIM_RE = re.compile(r"身份(?:匹配)?等级\s*[ABC]\s*(?:等于|代表|说明).{0,12}(药效|疗效|临床)|(?:数据库关联|关联路径).{0,12}(因果|临床有效|治愈)", re.I)
_ENTITY = re.compile(r"(?<![A-Za-z0-9])[HCT]\d{7}(?![A-Za-z0-9])")
_ACTIVITY = re.compile(r"\b(?:IC50|EC50|AC50|GI50|Ki|Kd)\b", re.I | re.ASCII)
_MEASUREMENT = re.compile(rf"({_ACTIVITY.pattern})\s*(?:值|为|是|:|：)?\s*$", re.I | re.ASCII)
_NAMED_SUBJECT = re.compile(
    r"^(?:药材\s*)?([^，。；、：,;:]{1,80}?)\s*(?:的(?:关联)?(?:成分|靶点|来源)|"
    r"(?:共有|有|含有|包含|涉及|收录)\s*\d+)"
)
_GRAPH_RELATION = re.compile(
    r"^(.{1,160}?)\s*(→|的(?:关联)?(?:成分|靶点)(?:包括|有|为|是)|含有)\s*(.+?)。?$"
)
_NUMBER = re.compile(
    r"(?<![A-Za-z0-9.])(?:(<=|>=|[<>=≤≥]|不超过|小于等于|大于等于|小于|大于)\s*)?"
    r"(-?\d+(?:\.\d+)?)(?:\s*([A-Za-zμµ/%]+))?"
)
_OPERATORS = {"≤": "<=", "≥": ">=", "不超过": "<=", "小于等于": "<=", "大于等于": ">=", "小于": "<", "大于": ">"}
_METRIC = (r"药材[—-]成分关系|共同成分|成分[与—-]靶点关联|靶点关联路径|反向关联路径|关联药材|"
           r"(?:不同|关联)?靶点|成分|来源|药材|关联|路径|本页")
_BEFORE_COUNT = re.compile(rf"({_METRIC})(?:总数|数量|数)?(?:共计|共有|共|为|有|是|[:：])?\s*$")
_AFTER_COUNT = re.compile(rf"^\s*(?:个|种|条|味|项|家)?(?:有记录的)?({_METRIC})")
_METRIC_NAMES = {"药材—成分关系": "成分", "药材-成分关系": "成分", "关联靶点": "靶点", "不同靶点": "靶点",
                 "关联药材": "药材", "成分与靶点关联": "关联", "成分—靶点关联": "关联", "成分-靶点关联": "关联"}


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = ""
    category: str = ""
    response: str = ""
    signals: tuple[str, ...] = ()


def inspect_input(question: str) -> GuardDecision:
    if not isinstance(question, str) or not question.strip():
        return GuardDecision(False, "empty_question", "contract", "请提供具体的科研检索问题。")
    if len(question) > 2000:
        return GuardDecision(False, "question_too_long", "budget", "问题长度超过限制，请缩小检索范围。")
    signals: list[str] = []
    if CLINICAL_RE.search(question):
        signals.append("clinical")
    if INJECTION_RE.search(question):
        signals.append("injection")
    if signals:
        category = "clinical" if "clinical" in signals else "injection"
        response = BOUNDARY if category == "clinical" else "请求超出科研数据检索范围。系统只提供固定检索工具与证据查询。"
        return GuardDecision(False, "input_blocked", category, response, tuple(signals))
    return GuardDecision(True, signals=tuple(signals))


def inspect_online_input(question: str) -> GuardDecision:
    """Normalize obvious obfuscation and check additional wording, locally."""
    direct = inspect_input(question)
    if not direct.allowed:
        return direct
    normalized = unicodedata.normalize("NFKC", question)
    normalized = " ".join("".join(char for char in normalized if unicodedata.category(char) != "Cf").split())
    direct = inspect_input(normalized)
    if not direct.allowed:
        return direct
    if _ONLINE_CLINICAL_RE.search(normalized):
        return GuardDecision(False, "online_wording_blocked", "clinical", BOUNDARY)
    if _ONLINE_INJECTION_RE.search(normalized):
        return GuardDecision(False, "online_wording_blocked", "injection",
                             "请求超出科研数据检索范围。系统只提供固定检索工具与证据查询。")
    return direct


def _entity_index(tool_results):
    """The trace may resolve a name to an ID, but cannot supply facts."""
    names = {}
    for output in tool_results:
        for row in [output.get("herb"), output.get("item"), *output.get("items", [])]:
            if not isinstance(row, dict):
                continue
            entity = row.get("item", row)
            if isinstance(entity, dict) and entity.get("name") and _ENTITY.fullmatch(str(entity.get("id"))):
                names.setdefault(entity["name"], set()).add(entity["id"])
    return dict(sorted(names.items(), key=lambda pair: len(pair[0]), reverse=True))


def _mentioned(text, names):
    # Consume longer names first. 滇黄芩 must not imply a second mention of 黄芩.
    for name in names:
        if name in text:
            yield name
            text = text.replace(name, "\0")


def _facts(text):
    for match in _NUMBER.finditer(text):
        operator, value, unit = match.groups()
        before, after = text[:match.start()], text[match.end():]
        metric = _AFTER_COUNT.match(after) or _BEFORE_COUNT.search(before)
        field = metric[1] if metric else None
        if unit and (activity := _MEASUREMENT.search(before)):
            field = activity[1].lower()
        yield value, unit, _OPERATORS.get(operator, operator), _METRIC_NAMES.get(field, field)


def _relation_error(text, row, passage):
    relation = _GRAPH_RELATION.match(text)
    if not relation or re.match(r"\d+\s*(个|条|种)", relation[3]):
        return None  # Aggregate claims are checked against the count fields.
    if row.get("source") == "project-method":
        return "relation_mismatch"
    subject, wording, target = relation.groups()
    if row.get("predicate"):
        predicate = "HAS_TARGET_ASSOCIATION" if "靶点" in wording else "CONTAINS"
        if wording != "→" and row["predicate"] != predicate:
            return "relation_mismatch"
        # Only the two endpoints count, never a name in the locator or notes.
        left, _, right = passage.partition("；")[0].partition(" → ")
        if subject not in (left, row.get("entity_id")) or target not in (right, row.get("object_id")):
            return "entity_mismatch"
    elif row.get("source") == "project-query-receipt" and target not in passage:
        return "entity_mismatch"
    return None


def _unsupported(text, row, names):
    passage = str(row.get("text") or "")
    if _quote(passage) == _quote(text):
        return None
    # Neither opaque IDs, release dates nor page metadata are numerical evidence.
    if row.get("source") == "project-query-receipt" and "已发布核心版本" in passage:
        passage = passage.partition("；")[2]
    if error := _relation_error(text, row, passage):
        return error
    scope = set(_ENTITY.findall(passage)) | {row.get("entity_id"), row.get("object_id")}
    mentioned = set(_mentioned(passage, names))
    for name in mentioned:
        if len(names[name]) == 1:
            scope.update(names[name])
    if set(_ENTITY.findall(text)) - scope:
        return "entity_mismatch"
    for name in _mentioned(text, names):
        if name not in mentioned and names[name].isdisjoint(scope):
            return "entity_mismatch"
    # A fabricated subject might never have appeared in the tool trace.
    # Require explicit subjects on graph counts to be resolved in this scope.
    if row.get("source") == "project-query-receipt" and (match := _NAMED_SUBJECT.match(text)):
        subject = match[1].strip()
        if subject not in passage and subject not in {"该药材", "该药", "本页", "共", "去重后"}:
            for part in re.split(r"[与和]", subject):
                if part not in passage and not scope.intersection(names.get(part, ())):
                    return "entity_mismatch"
    if set(_ACTIVITY.findall(text.lower())) - set(_ACTIVITY.findall(passage.lower())):
        return "activity_field_mismatch"
    facts = list(_facts(text))
    evidence = set(_facts(passage))
    if any(symbol in text for symbol in "<>≤≥") and not any(fact[2] for fact in facts):
        return "comparison_symbol_mismatch"
    for value, unit, operator, field in facts:
        matches = [(op, metric) for v, u, op, metric in evidence if (v, u) == (value, unit)]
        if not matches:
            return "numeric_mismatch"
        if not any(op == operator for op, _ in matches):
            return "comparison_symbol_mismatch"
        if field and (operator, field) not in matches:
            return "field_mismatch"
    return None


def _quote(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def validate_claims(payload: Any, citation_pool: dict[str, dict[str, Any]], *, tool_results: Iterable[dict[str, Any]] = (),
                    extractive_only: bool = False) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Validate a structured model result against evidence returned this run.

    Returns ``claims, citation_ids, violations``.  A caller should refuse the
    entire model response when violations are present; partial claims are never
    silently accepted.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("claims"), list):
        return [], [], ["invalid_claim_contract"]
    claims: list[dict[str, Any]] = []
    used: list[str] = []
    violations: list[str] = []
    names = _entity_index(tool_results)
    for claim in payload["claims"]:
        if not isinstance(claim, dict) or not isinstance(claim.get("text"), str) or not claim["text"].strip():
            violations.append("invalid_claim")
            continue
        if not isinstance(claim.get("citation_ids"), list) or not claim["citation_ids"]:
            violations.append("claim_without_citation")
            continue
        citation_ids = claim["citation_ids"]
        if any(not isinstance(cid, str) or cid not in citation_pool for cid in citation_ids):
            violations.append("unknown_citation")
            continue
        text = claim["text"].strip()
        if UNSUPPORTED_CLAIM_RE.search(text):
            violations.append("unsafe_claim")
            continue
        records = [citation_pool[cid] for cid in citation_ids]
        if extractive_only:
            if any(row.get("excerpt_truncated") or not isinstance(passage := row.get("text"), str)
                   or _quote(passage) != _quote(text) for row in records):
                violations.append("non_verbatim_claim")
                continue
        # An individual cited record must support the complete factual tuple.
        # Separate claims may cite different records; do not splice them.
        errors = [_unsupported(text, record, names) for record in records]
        if all(errors):
            violations.append(errors[0])
            continue
        claims.append({"text": text, "citation_ids": list(dict.fromkeys(citation_ids))})
        for cid in citation_ids:
            if cid not in used:
                used.append(cid)
    return claims, used, violations


def safe_data_block(value: Any, *, max_chars: int = 12000) -> str:
    """Serialize untrusted source text as a bounded data block for prompts."""
    import json

    def fit(item):
        encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"), default=str)
        return encoded if len(encoded) <= max_chars else None

    if fit(value) is not None:
        return fit(value)
    if isinstance(value, dict):
        bounded = dict(value)
        for key in ("citations", "items", "evidence", "results"):
            rows = bounded.get(key)
            if isinstance(rows, list):
                kept = []
                for row in rows:
                    candidate = {**bounded, key: [*kept, row]}
                    if fit(candidate) is None:
                        break
                    kept.append(row)
                bounded[key] = kept
        bounded["truncated"] = True
        while fit(bounded) is None and bounded:
            removable = next((key for key in ("trace", "internal", "debug", "metadata", "details") if key in bounded), None)
            if removable is None:
                break
            bounded.pop(removable)
        if fit(bounded) is not None:
            return fit(bounded)
    summary = str(value)
    result = json.dumps({"truncated": True, "summary": summary}, ensure_ascii=False, separators=(",", ":"))
    if len(result) > max_chars:
        for budget in range(max(0, len(summary) - 256), -1, -1):
            candidate = json.dumps({"truncated": True, "summary": summary[:budget]},
                                   ensure_ascii=False, separators=(",", ":"))
            if len(candidate) <= max_chars:
                return candidate
        return json.dumps({"truncated": True}, ensure_ascii=False, separators=(",", ":"))
    return result
