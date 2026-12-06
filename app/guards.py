"""Safety and contract guards shared by the Agent and Workflows."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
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
UNSUPPORTED_CLAIM_RE = re.compile(r"身份(?:匹配)?等级\s*[ABC]\s*(?:等于|代表|说明).{0,12}(药效|疗效|临床)|(?:数据库关联|关联路径).{0,12}(因果|临床有效|治愈)", re.I)
NUMBER_RE = re.compile(r"(?<![A-Za-z])(?:\d+(?:\.\d+)?)(?:\s*[<>]=?)?(?:\s*[A-Za-zμµ/%]+)?")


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


def validate_claims(payload: Any, citation_pool: dict[str, dict[str, Any]], *, tool_results: Iterable[dict[str, Any]] = ()) -> tuple[list[dict[str, Any]], list[str], list[str]]:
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
        # Numbers and comparison signs are facts, not wording. They must be
        # present in the cited evidence or the deterministic tool trace.
        if _numbers(text) - (_numbers(evidence_text) | _numbers(tool_text)):
            violations.append("numeric_mismatch")
            continue
        if any(symbol in text for symbol in ("<", ">", "<=", ">=")):
            if not any(symbol in evidence_text for symbol in ("<", ">", "<=", ">=")):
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

    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return text[:max_chars]
