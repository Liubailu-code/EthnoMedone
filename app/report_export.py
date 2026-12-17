"""One download contract for the HTTP API and the report workspace."""

import csv
import io
import json
from html import escape

from app.workflow_common import WorkflowConflict


def display_title(report: dict) -> str:
    # Historical signed reports contain the old draft suffix. Do not change
    # the signed object, even when presenting a completed historical run.
    return (report.get("title") or "科研证据调研报告").removesuffix("（草稿）")


def _payload(state: dict) -> dict:
    report = state.get("report")
    if state.get("status") != "completed" or not report:
        raise WorkflowConflict("报告尚未完成，暂不能导出。")
    evidence = {item["id"]: item for item in state.get("evidence", []) if item.get("id")}
    ids = report.get("citation_ids", [])
    if any(key not in evidence for key in ids):
        raise WorkflowConflict("报告引用的证据不完整，暂不能导出。")
    return {
        **{key: state.get(key) for key in (
            "run_id", "status", "question", "data_backend", "data_kind", "release_id",
            "scope_hash", "report_hash", "scope_approval", "final_approval",
        )},
        "display_title": display_title(report),
        "read_context": report.get("read_context") or state.get("read_context"),
        "text_release_id": report.get("reviewed_text", {}).get("text_release_id") or state.get("text_release_id"),
        "report": report,
        "evidence": [evidence[key] for key in ids],
    }


def _markdown(payload: dict) -> str:
    report = payload["report"]
    context = payload["read_context"] or {}
    evidence = payload["evidence"]
    numbers = {doc["id"]: index for index, doc in enumerate(evidence, 1)}
    lines = [
        f"# {escape(payload['display_title'])}", "",
        f"**研究问题**　{escape(payload['question'] or '')}", "",
        "## 审批及版本", "",
        f"- 报告编号 `{payload['run_id']}`", "- 状态　已完成",
    ]
    for key, label in (("scope", "范围审批"), ("final", "报告终审")):
        approval = payload.get(key + "_approval") or {}
        outcome = "已通过" if approval.get("decision") == "approved" else "未记录"
        lines.append(f"- {label}　{outcome}　{escape(approval.get('reviewer') or '')}")
        if approval.get("content_hash"):
            lines.append(f"- {label}摘要 `{approval['content_hash']}`")
    for label, value in (
        ("数据后端", payload["data_backend"]), ("数据类型", payload["data_kind"]),
        ("核心版本", context.get("core_release_id") or payload["release_id"]),
        ("证据版本", context.get("evidence_release_id")), ("解析版本", context.get("identity_release_id")),
        ("文献文本版本", payload["text_release_id"]),
    ):
        if value:
            lines.append(f"- {label} `{value}`")
    lines.extend(["", "## 结论", ""])
    for claim in report.get("claims", []):
        refs = " ".join(f"[{numbers[key]}]" for key in claim["citation_ids"])
        lines.append(f"- {escape(claim['text'])} {refs}")
    if report.get("limitations"):
        lines.extend(["", "## 报告限制", ""])
        lines.extend(f"- {escape(text)}" for text in report["limitations"])
    lines.extend(["", "## 引用依据", ""])
    for index, item in enumerate(evidence, 1):
        title = item.get("title") or "查询凭据"
        locator = item.get("source_locator") or item.get("source") or ""
        lines.extend([f"### [{index}] {escape(title)}", "", f"凭据 ID `{item['id']}`", ""])
        if locator:
            lines.extend([f"来源　{escape(locator)}", ""])
        if item.get("text"):
            # Indentation preserves literal excerpts, including line breaks and
            # Markdown-like data that could otherwise look like a new section.
            lines.extend("    " + line for line in item["text"].splitlines())
            lines.append("")
    return "\n".join(lines) + "\n"


def _csv(payload: dict) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("claim", "citation_id", "data_kind"))
    for claim in payload["report"].get("claims", []):
        for identifier in claim["citation_ids"]:
            writer.writerow((claim["text"], identifier, payload["data_kind"] or ""))
    return "\ufeff" + output.getvalue()


def _bibtex(payload: dict) -> str:
    entries = []
    for index, item in enumerate(payload["evidence"], 1):
        identifier = item["id"]
        title = str(item.get("title") or identifier).replace("{", "").replace("}", "")
        source = str(item.get("source_locator") or item.get("source") or "").replace("{", "").replace("}", "")
        if payload["data_kind"]:
            kind = str(payload["data_kind"]).replace("{", "").replace("}", "")
            source = f"{kind} · {source}"
        entries.append(f"@misc{{ethnomed{index},\n  title = {{{title}}},\n  note = {{{source} · {identifier}}}\n}}")
    return "\n\n".join(entries) + "\n"


def render_export(state: dict, file_format: str) -> tuple[str, str, str]:
    payload = _payload(state)
    if file_format == "json":
        return json.dumps(payload, ensure_ascii=False, indent=2), "application/json", "json"
    renderer, media_type, suffix = {
        "markdown": (_markdown, "text/markdown", "md"),
        "csv": (_csv, "text/csv", "csv"),
        "bibtex": (_bibtex, "application/x-bibtex", "bib"),
    }[file_format]
    return renderer(payload), media_type, suffix
