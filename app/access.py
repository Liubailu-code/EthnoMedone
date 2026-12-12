"""Operator authentication and bounded per-client research admission."""

import secrets
import time
from collections import OrderedDict, deque
from ipaddress import ip_address
from threading import BoundedSemaphore, Lock
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from app.settings import bounded_int, env_flag, env_text


def _loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def operator(request: Request) -> str | None:
    origin = request.headers.get("Origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "操作仅接受同源浏览器请求")
    token = env_text("ETHNOMED_OPERATOR_TOKEN").strip()
    host = request.client.host if request.client else ""
    if not token:
        if env_flag("ETHNOMED_REQUIRE_WRITE_AUTH") or not _loopback(host):
            raise HTTPException(403, "当前部署需要配置操作令牌")
        return None
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(401, "请输入操作令牌", headers={"WWW-Authenticate": "Bearer"})
    return env_text("ETHNOMED_OPERATOR_NAME", "operator").strip() or "operator"


OperatorDep = Annotated[str | None, Depends(operator)]


class ResearchLimiter:
    def __init__(self) -> None:
        self._lock = Lock()
        self._active = BoundedSemaphore(bounded_int("ETHNOMED_RESEARCH_CONCURRENCY", 8, 1, 64))
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def admit(self, client: str) -> None:
        now = time.monotonic()
        with self._lock:
            while self._hits and next(iter(self._hits.values()))[-1] <= now - 60:
                self._hits.popitem(last=False)
            hits = self._hits.get(client, deque())
            while hits and hits[0] <= now - 60:
                hits.popleft()
            limit = bounded_int("ETHNOMED_RESEARCH_PER_MINUTE", 30, 1, 600)
            if len(hits) >= limit or (client not in self._hits and len(self._hits) >= 4096):
                raise HTTPException(429, "科研查询过于频繁，请稍后重试", headers={"Retry-After": "60"})
            if not self._active.acquire(blocking=False):
                raise HTTPException(429, "科研查询服务繁忙，请稍后重试", headers={"Retry-After": "1"})
            hits.append(now)
            self._hits[client] = hits
            self._hits.move_to_end(client)

    def release(self) -> None:
        self._active.release()


def research_capacity(request: Request):
    limiter = request.app.state.research_limiter
    limiter.admit(request.client.host if request.client else "unknown")
    try:
        yield
    finally:
        limiter.release()
