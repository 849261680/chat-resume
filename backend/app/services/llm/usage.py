"""按已认证的业务请求记录模型 HTTP 尝试，观测失败不影响业务结果。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.infra.config import settings
from app.models.ai_usage import AIUsage
from app.runtime import resume_trace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Scope:
    """仅携带服务器选择的业务标识，异步任务继承上下文。"""

    engine: Engine
    user_id: int
    feature: str
    request_id: str


_scope: ContextVar[Scope | None] = ContextVar("ai_usage", default=None)


@contextmanager
def usage_scope(engine: Engine, user_id: int, feature: str):
    """生成内部关联编号，避免将用户可控的请求头写入账本。"""
    token = _scope.set(Scope(engine, user_id, feature, uuid4().hex))
    try:
        yield
    finally:
        _scope.reset(token)


def request_feature(path: str) -> str:
    """只保留业务类别，不保存路径上的资源标识。"""
    if path.endswith("/upload/resume"):
        return "resume_parse"
    if path.endswith("/upload/jd-ocr"):
        return "jd_ocr"
    if "/interviews/" in path:
        return "interview_report" if "/report" in path else "interview"
    return "resume_agent" if "/ai/" in path else "other"


def _tokens(value: Any) -> int | None:
    """区分缺失、无效计数和真实的零。"""
    return value if type(value) is int and 0 <= value <= 2147483647 else None


def _price(value: Any) -> Decimal:
    """费率以每百万 token 的美元价格表示。"""
    rate = Decimal(str(value))
    if not rate.is_finite() or rate < 0 or rate > 1000000:
        raise ValueError("invalid rate")
    return rate


def _estimate(row: AIUsage) -> None:
    """严格匹配供应商及请求模型，按调用时版本保存估算值。"""
    try:
        prices = json.loads(os.getenv("AI_PRICING_JSON", settings.AI_PRICING_JSON))
        price = prices[f"{row.provider}/{row.model}"]
        version = price["version"]
        if not isinstance(version, str) or not 0 < len(version.strip()) <= 64:
            return
        normal, output = _price(price["input"]), _price(price["output"])
        cached = _price(price.get("cached", normal))
    except (ValueError, KeyError, TypeError, InvalidOperation, AttributeError, RecursionError):
        return
    row.price_version = version
    if row.input_tokens is None or row.output_tokens is None:
        return
    if row.cached_tokens is None and normal != cached:
        return
    hits = row.cached_tokens or 0
    if hits > row.input_tokens:
        return
    total = normal * (row.input_tokens - hits) + cached * hits + output * row.output_tokens
    row.estimated_cost_usd = total / 1_000_000


def _save(engine: Engine, row: AIUsage) -> int:
    """独立事务提交，不回滚或提交业务会话。"""
    with Session(engine, expire_on_commit=False) as db:
        db.add(row)
        db.commit()
        return row.id


class Attempt:
    """仅提取数值字段，忽略消息、工具参数和推理文本。"""

    def __init__(self, scope: Scope, provider: str, model: str, feature: str | None):
        """为每次发送（含重试）单独计时。"""
        self.span = resume_trace.child("model.attempt")
        self.start = monotonic()
        self.engine = scope.engine
        self.saved = False
        self.cancelled = False
        self.row = AIUsage(
            user_id=scope.user_id, request_id=scope.request_id, feature=feature or scope.feature,
            provider=provider.lower(), model=model, status="incomplete",
        )

    def observe(self, data: bytes) -> None:
        """兼容 Chat Completions、Responses 及 DeepSeek 的缓存字段。"""
        if data == b"[DONE]":
            if self.row.status != "failed":
                self.row.status = "success"
            return
        try:
            event = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        if event.get("error") or event.get("type") in ("error", "response.failed"):
            self.row.status = "failed"
        elif event.get("type") == "response.completed" and self.row.status != "failed":
            self.row.status = "success"
        payload = event.get("response") or event
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if not isinstance(usage, dict) or not usage:
            return
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
        hits = details.get("cached_tokens") if isinstance(details, dict) else None
        self.row.input_tokens = _tokens(usage.get("prompt_tokens", usage.get("input_tokens")))
        self.row.output_tokens = _tokens(usage.get("completion_tokens", usage.get("output_tokens")))
        self.row.cached_tokens = _tokens(usage.get("prompt_cache_hit_tokens", hits))
        misses = _tokens(usage.get("prompt_cache_miss_tokens"))
        inputs = self.row.input_tokens
        if self.row.cached_tokens is None and inputs is not None and misses is not None:
            self.row.cached_tokens = _tokens(inputs - misses)

    async def finish(self) -> None:
        """每次尝试最多写入一次，日志不输出异常正文。"""
        if self.saved:
            return
        self.saved = True
        self.row.latency_ms = int((monotonic() - self.start) * 1000)
        status = "cancelled" if self.cancelled else self.row.status
        data = self.span.span_data.data if self.span else {}
        try:
            _estimate(self.row)
            cost = self.row.estimated_cost_usd
            data.update(
                usage_request_id=self.row.request_id, http_status=self.row.http_status,
                duration_ms=self.row.latency_ms, input_tokens=self.row.input_tokens,
                output_tokens=self.row.output_tokens, cached_tokens=self.row.cached_tokens,
                cost_usd=str(cost) if cost is not None else None,
            )
            data["usage_id"] = await asyncio.to_thread(_save, self.engine, self.row)
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:
            data["ledger"] = "failed"
            logger.warning("ai_usage.write_failed type=%s", type(exc).__name__)
        finally:
            resume_trace.finish(self.span, status, None if status == "success" else "model_" + status)


class UsageStream(httpx.AsyncByteStream):
    """透明转交已解压的流，同时按行读取 SSE 用量。"""

    def __init__(self, response: httpx.Response, attempt: Attempt):
        """只缓存当前不完整的一行。"""
        self.response = response
        self.attempt = attempt

    async def __aiter__(self):
        """分片无需等待下一帧，重复累计 usage 取最后一次。"""
        pending = b""
        try:
            async for chunk in self.response.aiter_bytes():
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    self._line(line)
                pending = pending[:65536]
                yield chunk
            self._line(pending)
        except BaseException as exc:
            self.attempt.cancelled = isinstance(exc, (asyncio.CancelledError, GeneratorExit))
            self.attempt.row.status = "failed"
            await self.aclose()
            raise

    def _line(self, line: bytes) -> None:
        """忽略 SSE 心跳。"""
        if line.startswith(b"data:"):
            self.attempt.observe(line[5:].strip())

    async def aclose(self) -> None:
        """客户端提前结束读取也保留观测结果。"""
        try:
            await self.response.aclose()
        finally:
            await self.attempt.finish()


class ModelClient(httpx.AsyncClient):
    """在 SDK 重试层下方记录每次发送，避免按 Agent 汇总重复入账。"""

    def __init__(self, provider: str, model: str, feature: str | None, **kwargs: Any):
        """保留原有 HTTP 超时与连接设置。"""
        super().__init__(**kwargs)
        self.labels = provider, model, feature

    async def _send_model(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        """Gateway 拒绝时保留状态码，避免 SDK 和日志回显上游错误正文。"""
        response = await super().send(request, **kwargs)
        if self.labels[0] != "gateway" or response.is_success:
            return response
        await response.aclose()
        return httpx.Response(response.status_code, request=request,
                              json={"error": {"message": "AI Gateway request failed"}})

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        """非流式直接读取已缓冲响应，流式在关闭时落库。"""
        scope = _scope.get()
        if scope is None:
            return await self._send_model(request, **kwargs)
        attempt = Attempt(scope, *self.labels)
        try:
            response = await self._send_model(request, **kwargs)
        except BaseException as exc:
            attempt.cancelled = isinstance(exc, asyncio.CancelledError)
            attempt.row.status = "failed"
            await attempt.finish()
            raise
        attempt.row.http_status = response.status_code
        if not response.is_success:
            attempt.row.status = "failed"
        elif kwargs.get("stream"):
            headers = response.headers.copy()
            for key in ("content-encoding", "content-length"):
                headers.pop(key, None)
            return httpx.Response(
                response.status_code, headers=headers, request=request, extensions=response.extensions,
                stream=UsageStream(response, attempt),
            )
        else:
            attempt.row.status = "success"
            attempt.observe(response.content)
        await attempt.finish()
        return response


def model_client(provider: str, model: str, *, feature: str | None = None, **kwargs: Any) -> httpx.AsyncClient:
    """离线评测与非用户请求保持原客户端行为。"""
    if _scope.get() is None and provider != "gateway":
        return httpx.AsyncClient(**kwargs)
    return ModelClient(provider, model, feature, **kwargs)
