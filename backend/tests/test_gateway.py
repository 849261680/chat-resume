"""Gateway 配置边界与真实 HTTP 客户端回归。"""

import json

import httpx
import pytest
from pydantic import SecretStr

from app.infra.config import settings
from app.services.llm.chat_service import ChatService
from app.services.processing.jd_ocr_service import JDOcrService
from app.services.processing.resume_parser import AIResumeParser


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    """只使用测试凭据。"""
    monkeypatch.setattr(settings, "OPENAI_AGENTS_PROVIDER", "gateway")
    monkeypatch.setattr(settings, "AI_GATEWAY_API_KEY", SecretStr("fixture-only"))
    monkeypatch.setattr(settings, "AI_GATEWAY_MODEL", "fixture/chat")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 402, 403, 429])
async def test_gateway_failure(monkeypatch, caplog, status):
    """忽略调用者覆盖，不泄漏上游错误或换模型。"""
    seen = []

    async def respond(self, request):
        """模拟含敏感信息的拒绝响应。"""
        seen.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer fixture-only"
        assert json.loads(request.content)["model"] == "fixture/chat"
        return httpx.Response(status, text="fixture-only")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    async with ChatService(model="other/model", api_base="https://invalid.example",
                           extra_headers={"Authorization": "unsafe"}) as chat:
        with pytest.raises(Exception) as error:
            await chat.chat_completion(messages=[{"role": "user", "content": "Hi"}])
    assert seen == ["https://ai-gateway.vercel.sh/v1/chat/completions"]
    assert str(status) in str(error.value)
    assert "fixture-only" not in str(error.value) + caplog.text + repr(settings.AI_GATEWAY_API_KEY)


def test_gateway_routing(monkeypatch):
    """旧解析和视觉回退配置不能绕过 Gateway。"""
    monkeypatch.setenv("RESUME_PARSER_PROVIDER", "deepseek")
    monkeypatch.setattr(settings, "AI_GATEWAY_RESUME_PARSER_MODEL", "fixture/parser")
    monkeypatch.setattr(settings, "AI_GATEWAY_VISION_MODEL", "fixture/vision")
    assert AIResumeParser().model == "fixture/parser"
    assert JDOcrService._candidate_models() == ["fixture/vision"]


def test_missing_credentials(monkeypatch):
    """配置错误在发请求前失败。"""
    monkeypatch.setattr(settings, "AI_GATEWAY_MODEL", "bare")
    with pytest.raises(ValueError, match="provider/model"):
        ChatService()
    monkeypatch.setattr(settings, "AI_GATEWAY_API_KEY", SecretStr(""))
    with pytest.raises(ValueError, match="AI_GATEWAY_API_KEY"):
        AIResumeParser()
    monkeypatch.setattr(settings, "AI_GATEWAY_API_KEY", SecretStr("fixture-only\ninvalid"))
    with pytest.raises(ValueError, match="格式错误") as error:
        ChatService()
    assert "fixture-only" not in str(error.value)


@pytest.mark.asyncio
async def test_agent_quota(monkeypatch, caplog):
    """使用真实 OpenAI 客户端，额度耗尽时禁止重试和明文错误。"""
    from openai import RateLimitError
    from pi_agent_core import SimpleStreamOptions
    from app.agents.resume.agent import ResumeAgent
    from app.runtime.openai_agents_adapter import (
        OpenAIAgentsStreamAdapter, build_openai_agents_loop_config,
    )

    seen = []

    async def reject(self, request):
        """记录不含凭据的请求元数据。"""
        seen.append((str(request.url), json.loads(request.content)["model"]))
        assert request.headers["Authorization"] == "Bearer fixture-only"
        return httpx.Response(429, json={"error": {"message": "fixture-only"}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)
    loop = build_openai_agents_loop_config(ResumeAgent().definition)
    assert loop.api_key is None
    model = loop.model
    adapter = OpenAIAgentsStreamAdapter()
    config = adapter.run_config(model, SimpleStreamOptions(api_key="ignored"))
    assert config.tracing_disabled and model.api == "chat_completions"
    assert adapter.client is not None
    async with adapter.client as client:
        with pytest.raises(RateLimitError) as error:
            await client.chat.completions.create(
                model=model.id, stream=True, messages=[{"role": "user", "content": "Hi"}],
            )
    assert seen == [("https://ai-gateway.vercel.sh/v1/chat/completions", "fixture/chat")]
    assert "fixture-only" not in str(error.value) + caplog.text


@pytest.mark.asyncio
async def test_gateway_vision_and_review(monkeypatch):
    """视觉和评审分别按服务端指定的模型发送。"""
    monkeypatch.setattr(settings, "AI_GATEWAY_VISION_MODEL", "fixture/vision")
    monkeypatch.setattr(settings, "AI_GATEWAY_CHAT_MODEL", "fixture/review")
    seen = []

    async def respond(self, request):
        """返回兼容的非流式消息。"""
        payload = json.loads(request.content)
        assert payload["stream"] is False
        assert "tools" not in payload
        seen.append(payload["model"])
        parts = [{"type": "text", "text": "res"}, {"type": "text", "text": "ult"}]
        return httpx.Response(200, json={"choices": [{"message": {"content": parts}}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    assert await JDOcrService().extract_text_from_image(b"test", "image/png") == "result"
    async with ChatService(feature="resume_review") as chat:
        await chat.chat_completion(messages=[{"role": "user", "content": "Hi"}])
    assert seen == ["fixture/vision", "fixture/review"]
