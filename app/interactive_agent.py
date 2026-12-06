"""InteractiveResearchAgent with deterministic/offline and bounded LLM modes."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx

from app import agent as legacy_agent
from app import service, tools
from app.guards import GuardDecision, inspect_input, safe_data_block, validate_claims
from app.model_adapter import ModelAdapter, ModelAdapterError


SYSTEM_PROMPT = """你是科研数据检索助手。只能调用给定固定工具，不能生成或执行 SQL/Cypher/代码。
先解析实体，歧义必须返回候选并请求确认；数据库关联不代表药效、因果或临床疗效。
只能使用工具返回证据，最终输出 JSON：{"claims":[{"text":"...","citation_ids":["..."]}],"limitations":["..."]}。"""


class AgentBudgetExceeded(RuntimeError):
    pass


class InteractiveResearchAgent:
    def __init__(self, *, adapter: ModelAdapter | None = None, max_steps: int = 8,
                 max_rounds: int = 4, timeout_seconds: float = 80.0):
        self.adapter = adapter or ModelAdapter()
        self.max_steps = max(1, max_steps)
        self.max_rounds = max(1, max_rounds)
        self.timeout_seconds = max(0.1, timeout_seconds)

    def run(self, question: str, *, mode: str = "offline", top_k: int = 6) -> dict[str, Any]:
        run_id = uuid.uuid4().hex
        started = time.perf_counter()
        result: dict[str, Any] = {"run_id": run_id, "question": question, "mode": mode, "status": "completed",
                                  "answer": "", "claims": [], "citations": [], "trace": [], "limitations": [],
                                  "backend": service.backend(), "degraded": False}
        guard = inspect_input(question)
        if not guard.allowed:
            result.update(status="refused", answer=guard.response, guard={"category": guard.category, "reason": guard.reason})
            result["timing_ms"] = round((time.perf_counter() - started) * 1000, 2)
            return result
        if mode not in {"offline", "llm", "auto"}:
            result.update(status="refused", answer="mode 必须是 offline、llm 或 auto。")
            return result
        try:
            with service.request_scope():
                if mode == "offline":
                    return self._offline(result, question, top_k, started)
                try:
                    if not self.adapter.configured:
                        raise ModelAdapterError("model adapter is not configured")
                    return self._llm(result, question, top_k, started)
                except (ModelAdapterError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    if mode != "auto":
                        result.update(status="refused", answer="模型服务未返回可验证结果，已停止生成；可改用离线模式核查数据。")
                    else:
                        # Degradation is explicit in both response and trace.
                        result["degraded"] = True
                        result["trace"].append({"step": len(result["trace"]) + 1, "tool": "model_adapter",
                                                "status": "degraded", "detail": str(exc)[:200]})
                        return self._offline(result, question, top_k, started)
        except Exception as exc:
            result.update(status="refused", answer="执行未产生可验证结果，已停止生成。")
            result["trace"].append({"step": len(result["trace"]) + 1, "tool": "generation_guard", "status": "rejected", "detail": str(exc)[:200]})
        result["timing_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return result

    def _offline(self, result: dict[str, Any], question: str, top_k: int, started: float) -> dict[str, Any]:
        # Keep the proven deterministic parser as the baseline implementation;
        # this wrapper adds a stable Agent contract and degradation marker.
        legacy = legacy_agent.ask(question, "offline", top_k)
        for item in legacy.get("trace", []):
            result["trace"].append(item)
        result.update(status=legacy.get("status", "refused"), answer=legacy.get("answer", ""),
                      citations=legacy.get("citations", []), limitations=legacy.get("limitations", []),
                      read_context=legacy.get("read_context"))
        result["timing_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return result

    def _call(self, result: dict[str, Any], name: str, arguments: dict[str, Any], pool: dict[str, Any], top_k: int) -> dict[str, Any]:
        if len(result["trace"]) >= self.max_steps:
            raise AgentBudgetExceeded("tool budget exceeded")
        arguments = dict(arguments)
        if "limit" in arguments:
            arguments["limit"] = min(int(arguments["limit"]), top_k)
        started = time.perf_counter()
        output = tools.execute(name, arguments)
        for citation in output.get("citations", []):
            if isinstance(citation, dict) and citation.get("id"):
                pool[citation["id"]] = citation
        result["trace"].append({"step": len(result["trace"]) + 1, "tool": name, "status": "completed",
                                "arguments": arguments, "citation_count": len(output.get("citations", [])),
                                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2)})
        return output

    def _llm(self, result: dict[str, Any], question: str, top_k: int, started: float) -> dict[str, Any]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT},
                                          {"role": "user", "content": question}]
        pool: dict[str, Any] = {}
        tool_results: list[dict[str, Any]] = []
        for round_no in range(self.max_rounds):
            if time.perf_counter() - started > self.timeout_seconds:
                raise AgentBudgetExceeded("time budget exceeded")
            response = self.adapter.chat(messages, tools=tools.schemas(), max_tokens=top_k * 300)
            message = response.payload.get("choices", [{}])[0].get("message", {})
            if not isinstance(message, dict):
                raise ValueError("invalid provider message")
            calls = message.get("tool_calls") or []
            if not calls:
                content = message.get("content") or ""
                if content.startswith("```json"):
                    content = content.removeprefix("```json").removesuffix("```").strip()
                payload = json.loads(content)
                claims, used, violations = validate_claims(payload, pool, tool_results=tool_results)
                if violations:
                    raise ValueError("generation guard: " + ",".join(violations))
                result.update(status="completed", claims=claims, citations=[pool[item] for item in used],
                              limitations=payload.get("limitations", []), answer=json.dumps(payload, ensure_ascii=False))
                return result
            messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
            for call in calls:
                function = call.get("function", {})
                name = function.get("name")
                arguments = json.loads(function.get("arguments", "{}"))
                output = self._call(result, name, arguments, pool, top_k)
                if output.get("resolution") == "ambiguous":
                    result.update(status="needs_clarification", answer="名称存在多个候选，请确认业务 ID。", candidates=output.get("items", []))
                    return result
                tool_results.append(output)
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": safe_data_block(output)})
        raise AgentBudgetExceeded("round budget exceeded")


def run_research_agent(question: str, *, mode: str = "offline", top_k: int = 6) -> dict[str, Any]:
    return InteractiveResearchAgent().run(question, mode=mode, top_k=top_k)
