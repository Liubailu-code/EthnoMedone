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
NUMBER_RE = re.compile(r"(?<![A-Za-z])(?:\d+(?:\.\d+)?)(?:\s*[<>]=?)?(?:\s*[A-Za-zμµ/%]+)?")
_COMPARISON_RE = re.compile(r"(<=|>=|<|>|\u2264|\u2265)\s*(\d+(?:\.\d+)?)(?:\s*([A-Za-z\u03bc\u00b5/%]+))?")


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


def _flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_flatten_text(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_flatten_text(v) for v in value)
    return str(value)


def _numbers(text: str) -> set[str]:
    return {re.sub(r"\s+", "", value) for value in NUMBER_RE.findall(text)}


def _comparisons(text: str) -> set[tuple[str, str, str]]:
    operators = {"\u2264": "<=", "\u2265": ">="}
    return {(operators.get(op, op), value, unit) for op, value, unit in _COMPARISON_RE.findall(text)}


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
    tool_text = " ".join(_flatten_text(item) for item in tool_results)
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
        evidence_text = " ".join(_flatten_text(citation_pool[cid]) for cid in citation_ids)
        if extractive_only:
            records = [citation_pool[cid] for cid in citation_ids]
            if any(row.get("excerpt_truncated") or not isinstance(passage := row.get("text"), str)
                   or _quote(passage) != _quote(text) for row in records):
                violations.append("non_verbatim_claim")
                continue
        # Numbers and comparison signs are facts, not wording. They must be
        # present in the cited evidence or the deterministic tool trace.
        if _numbers(text) - (_numbers(evidence_text) | _numbers(tool_text)):
            violations.append("numeric_mismatch")
            continue
        comparisons = _comparisons(text)
        cited_comparisons = {comparison for cid in citation_ids for comparison in _comparisons(
            str(citation_pool[cid].get("text", "")))}
        if comparisons - cited_comparisons or (not comparisons and any(symbol in text for symbol in "<>\u2264\u2265")):
            violations.append("comparison_symbol_mismatch")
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
