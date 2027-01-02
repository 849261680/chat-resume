"""
AI 聊天服务模块

提供 OpenAI 兼容的统一 AI 聊天接口。
"""

import asyncio
import logging
from time import perf_counter
from typing import Any, Dict, List, Optional

import httpx

from app.services.llm import gateway
from app.services.llm.usage import model_client

from app.infra.config import settings

logger = logging.getLogger(__name__)


class ChatService:
    """用于封装 OpenAI 兼容聊天接口的异步调用。"""

    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        provider_name: str = "OpenRouter",
        feature: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ):
        """用于初始化聊天服务并允许按场景覆盖模型。"""
        if gateway.enabled():
            provider_name = "gateway"
            api_key = gateway.api_key()
            api_base = gateway.BASE_URL
            override = (
                settings.AI_GATEWAY_VISION_MODEL if feature == "jd_ocr"
                else settings.AI_GATEWAY_CHAT_MODEL
            )
            model = gateway.model_id(override)
        self.provider_name = provider_name
        self.api_key = api_key if api_key is not None else settings.OPENROUTER_API_KEY
        self.api_base = api_base if api_base is not None else settings.OPENROUTER_API_BASE
        self.model = model or settings.OPENROUTER_MODEL
        self.timeout = httpx.Timeout(
            connect=settings.OPENROUTER_CONNECT_TIMEOUT_SECONDS,
            read=settings.OPENROUTER_READ_TIMEOUT_SECONDS,
            write=settings.OPENROUTER_WRITE_TIMEOUT_SECONDS,
            pool=settings.OPENROUTER_READ_TIMEOUT_SECONDS,
        )
        self.max_retries = max(0, settings.OPENROUTER_MAX_RETRIES)
        self.retry_backoff_seconds = max(0.0, settings.OPENROUTER_RETRY_BACKOFF_SECONDS)
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if gateway.enabled():
            self.max_retries = 0
        else:
            self.headers.update({
                "HTTP-Referer": "https://chat-resume.com",
                "X-Title": "Chat Resume AI Assistant",
                **(extra_headers or {}),
            })
        self.client = model_client(provider_name, self.model, feature=feature, timeout=self.timeout)

    async def __aenter__(self):
        """上下文管理器入口"""
        return self

    async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
        """上下文管理器出口"""
        await self.close()

    async def close(self):
        """关闭 HTTP 客户端"""
        await self.client.aclose()

    async def chat_completion(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        *,
        system_prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """发送非流式聊天请求，保留调用方已有的系统提示。"""
        if not self.api_key:
            raise ValueError(f"未配置 {self.provider_name} API 密钥")

        if system_prompt and (not messages or messages[0].get("role") != "system"):
            messages = [{"role": "system", "content": system_prompt}] + messages

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens

        started_at = perf_counter()
        response = await self._post_with_retries(f"{self.api_base}/chat/completions", payload)
        logger.info(
            "%s non-stream completed model=%s elapsed=%.2fs",
            self.provider_name,
            self.model,
            perf_counter() - started_at,
        )
        return response.json()

    @staticmethod
    def _coerce_content_text(value: Any) -> Optional[str]:
        """用于转换content文本。"""
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts: List[str] = []
            for item in value:
                if isinstance(item, str):
                    parts.append(item)
                    continue
                if not isinstance(item, dict):
                    continue
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                    continue
                content = item.get("content")
                if item.get("type") == "text" and isinstance(content, str):
                    parts.append(content)
            return "".join(parts)
        return None

    async def _post_with_retries(
        self, url: str, payload: Dict[str, Any]
    ) -> httpx.Response:
        """用于处理POST 请求with重试。"""
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                logger.debug(
                    "%s request attempt=%s model=%s max_retries=%s",
                    self.provider_name,
                    attempt + 1,
                    self.model,
                    self.max_retries,
                )
                response = await self.client.post(
                    url,
                    json=payload,
                    headers=self.headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                body = e.response.text[:500]
                logger.warning(
                    "%s HTTP error attempt=%s status=%s body=%s",
                    self.provider_name,
                    attempt + 1,
                    status,
                    body,
                )
                # 4xx 通常是不可恢复错误，直接抛出
                if 400 <= status < 500 and status != 429:
                    raise Exception(f"AI服务请求失败: {status} - {body}") from e
                last_error = e
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.NetworkError,
            ) as e:
                logger.warning(
                    "%s network error attempt=%s type=%s message=%s",
                    self.provider_name,
                    attempt + 1,
                    type(e).__name__,
                    str(e),
                )
                last_error = e
            except Exception as e:
                logger.exception(
                    "%s unexpected error attempt=%s",
                    self.provider_name,
                    attempt + 1,
                )
                last_error = e

            if attempt < self.max_retries:
                await asyncio.sleep(self.retry_backoff_seconds * (attempt + 1))

        if isinstance(last_error, httpx.HTTPStatusError):
            raise Exception(
                "AI服务请求失败: "
                f"{last_error.response.status_code} - "
                f"{last_error.response.text[:500]}"
            ) from last_error
        raise Exception(
            f"AI服务请求异常: {str(last_error) if last_error else 'unknown error'}"
        )
