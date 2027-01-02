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
    from app.runtime.openai_agents_adapter import (
        ModelProvider, normalized_openai_agents_provider, openai_agents_chat_model_name,
    )

    seen = []

    async def reject(self, request):
        """记录不含凭据的请求元数据。"""
        seen.append((str(request.url), json.loads(request.content)["model"]))
        assert request.headers["Authorization"] == "Bearer fixture-only"
        return httpx.Response(429, json={"error": {"message": "fixture-only"}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)
    provider = normalized_openai_agents_provider()
    name = openai_agents_chat_model_name()
    adapter = ModelProvider()
    config = adapter.run_config(provider, name)
    assert config.tracing_disabled and provider == "gateway"
    assert adapter.client is not None
    async with adapter.client as client:
        with pytest.raises(RateLimitError) as error:
            await client.chat.completions.create(
                model=name, stream=True, messages=[{"role": "user", "content": "Hi"}],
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


@pytest.mark.asyncio
async def test_sdk_gateway_approval_roundtrip(monkeypatch):
    """Real SDK, HTTP serialization and replay with only the network replaced."""
    import asyncio
    from app.agents.resume.agent import ResumeAgent
    from evals.run_local import sample_resume

    requests = []
    proposal = {"section": "work_experience", "item_id": "work_1", "bullet_id": "hl_1",
                "text": "维护多个后台服务，支撑日活 10 万用户", "reason": "补充已确认业务规模"}

    async def respond(self, request):
        """Stream split arguments, then the answer to the approved tool result."""
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "fixture/chat" and body["stream"]
        assert body["parallel_tool_calls"] is False
        args = json.dumps(proposal)
        chunks = [
            {"role": "assistant", "tool_calls": [{"index": 0, "id": "edit", "type": "function",
             "function": {"name": "update_bullet", "arguments": args[:20]}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": args[20:]}}]},
        ] if len(requests) == 1 else [{"role": "assistant", "content": "收到"}, {"content": "。"}]
        finish = "tool_calls" if len(requests) == 1 else "stop"
        base = dict(id=f"chatcmpl-{len(requests)}", object="chat.completion.chunk", created=12, model="fixture/chat")
        frames: list[dict] = [dict(base, choices=[dict(index=0, delta=d, finish_reason=None)]) for d in chunks]
        frames.append(dict(base, choices=[dict(index=0, delta={}, finish_reason=finish)]))
        frames.append(dict(base, choices=[], usage=dict(prompt_tokens=5, completion_tokens=3, total_tokens=8)))
        wire = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
        return httpx.Response(200, content=wire, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    resume = sample_resume()
    review = asyncio.Queue()
    events = []
    history = [{"role": "user", "content": "之前"}, {"role": "assistant", "content": "你好"}]
    async for event in ResumeAgent().optimize_stream(
        "优化工作经历，实际支撑日活 10 万用户", resume, history, confirmation_queue=review,
    ):
        events.append(event)
        if event.get("tool_pending"):
            assert resume["work_experience"][0]["highlights"][0]["text"] == "维护多个后台服务"
            review.put_nowait(True)
    assert len(requests) == 2
    assert requests[1]["messages"][-1]["tool_call_id"] == "edit"
    assert resume["work_experience"][0]["highlights"][0]["text"] == proposal["text"]
    assert sum(bool(e.get("tool_confirmed")) for e in events) == 1
    assert "".join(e.get("content", "") for e in events).endswith("收到。")
    assert next(e for e in events if e.get("llm_response"))["usage"]["total_tokens"] == 16
