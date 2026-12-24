"""用本地 HTTP 响应检查账本、计费、重试及流式透明性。"""
import json
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models.ai_usage import AIUsage
from app.services.llm.usage import usage_scope, model_client


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """每个用例独享文件数据库与虚构费率。"""
    engine = create_engine(f"sqlite:///{tmp_path}/usage.db")
    AIUsage.metadata.tables["ai_usage"].create(engine)
    monkeypatch.setenv("AI_PRICING_JSON", json.dumps({
        "deepseek/deepseek-flash": {"version": "fixture", "input": "2", "cached": "0.5", "output": "3"},
    }))
    with usage_scope(engine, 42, "resume_parse"), Session(engine) as db:
        yield db
    engine.dispose()


@pytest.mark.asyncio
async def test_retries_privacy_and_cache(ledger):
    """重试分别记录，缓存已包含在输入内，不重复计费。"""
    replies = iter([
        httpx.ConnectTimeout("secret"),
        httpx.Response(429, json={"error": "secret"}),
        httpx.Response(200, json={"choices": [{"text": "secret"}], "usage": {
            "prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "completion_tokens": 30,
        }}),
    ])

    def handler(request):
        """依次模拟网络错误、限流和成功。"""
        item = next(replies)
        if isinstance(item, Exception):
            raise item
        return item

    async with model_client("deepseek", "deepseek-flash", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.post("https://test/", json={"prompt": "secret"})
        await client.post("https://test/")
        await client.post("https://test/")
    rows = list(ledger.scalars(select(AIUsage).order_by(AIUsage.id)))
    assert [row.status for row in rows] == ["failed", "failed", "success"]
    assert len({row.request_id for row in rows}) == 1
    assert rows[0].estimated_cost_usd is None
    assert rows[1].http_status == 429
    assert rows[2].estimated_cost_usd == Decimal("0.00026")
    assert rows[2].price_version == "fixture"
    assert rows[2].user_id == 42
    assert "secret" not in str([vars(row) for row in rows])


class Chunks(httpx.AsyncByteStream):
    """把 SSE 数据分片，模拟跨包的最后一个 usage 事件。"""

    async def __aiter__(self):
        """发送重复的累计用量和终止帧。"""
        yield b'data: {"choices":[]}\n\ndata: {"usa'
        yield b'ge":{"input_tokens":60,"output_tokens":6,"input_tokens_details":{"cached_tokens":10}}}\n\n'
        yield b'data: [DONE]\n\n'


@pytest.mark.asyncio
async def test_sse_and_unknown_prices(ledger):
    """保持原始流，未知价格不伪装为免费。"""
    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Chunks()))
    async with model_client("openai", "other", transport=transport) as client:
        async with client.stream("POST", "https://test/") as resp:
            assert await resp.aread() == b"".join([chunk async for chunk in Chunks()])
    row = ledger.scalars(select(AIUsage)).one()
    assert (row.input_tokens, row.cached_tokens, row.output_tokens) == (60, 10, 6)
    assert row.estimated_cost_usd is None
    assert row.status == "success"


@pytest.mark.asyncio
async def test_missing_usage_and_report_isolation(ledger):
    """缺失缓存、未知价格、缺失用量均保持未知，并按用户隔离日报。"""
    from datetime import datetime, timezone
    from scripts.ai_usage_report import daily_report

    responses = iter([{}, {"usage": {"prompt_tokens": 100, "completion_tokens": 30}}])
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=next(responses)))
    async with model_client("deepseek", "deepseek-flash", transport=transport) as client:
        await client.post("https://test/")
        await client.post("https://test/")
    today = datetime.now(timezone.utc).date()
    [group] = daily_report(ledger, today, 42, True)
    assert group["unknown_cost_attempts"] == group["attempts"] == 2
    assert group["requests"] == 1 and group["known_cost_usd"] is None
    assert daily_report(ledger, today, 43) == []


@pytest.mark.asyncio
async def test_write_failure_does_not_break_response(ledger, monkeypatch):
    """模拟观测数据库异常，仍然返回模型回复。"""
    from app.services.llm import usage

    def fail(*args):
        """模拟数据库拒绝写入。"""
        raise RuntimeError("unavailable")

    monkeypatch.setattr(usage, "_save", fail)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"answer": "ok"}))
    async with model_client("openai", "test", transport=transport) as client:
        assert (await client.post("https://test/")).json()["answer"] == "ok"


@pytest.mark.asyncio
async def test_broken_stream_and_price_versions(ledger, monkeypatch):
    """提前关闭及不合法价格不会吞掉模型结果或捏造金额。"""
    monkeypatch.setenv("AI_PRICING_JSON", "not json")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Chunks()))
    async with model_client("deepseek", "deepseek-flash", transport=transport) as client:
        async with client.stream("POST", "https://test/") as resp:
            await anext(resp.aiter_bytes())
        async with client.stream("POST", "https://test/") as resp:
            await resp.aread()
    first, second = ledger.scalars(select(AIUsage).order_by(AIUsage.id))
    assert first.status == "incomplete"
    assert second.status == "success" and second.estimated_cost_usd is None


@pytest.mark.asyncio
async def test_feature_scope_and_explicit_zero(ledger, monkeypatch):
    """面试报告独立归类，明确的零与缺失值分开统计。"""
    from app.services.llm.usage import request_feature

    assert request_feature("/api/interviews/2/report/stream") == "interview_report"
    assert request_feature("/api/interviews/2/messages") == "interview"
    assert request_feature("/api/upload/jd-ocr") == "jd_ocr"
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "prompt_cache_hit_tokens": 0}
    }))
    async with model_client("deepseek", "deepseek-flash", transport=transport) as client:
        await client.post("https://test/")
        monkeypatch.setenv("AI_PRICING_JSON", "{}")
        await client.post("https://test/")
    priced, unknown = ledger.scalars(select(AIUsage).order_by(AIUsage.id))
    assert priced.estimated_cost_usd == 0
    assert unknown.estimated_cost_usd is None


@pytest.mark.asyncio
async def test_concurrent_request_scopes(ledger):
    """并行的用户、请求与功能不串账。"""
    import asyncio

    async def call(uid, feature):
        """异步切换后检查请求上下文归属。"""
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"usage": {
            "prompt_tokens": 100, "prompt_cache_miss_tokens": 80, "completion_tokens": 30,
        }}))
        with usage_scope(ledger.get_bind().engine, uid, feature):
            async with model_client("deepseek", "deepseek-flash", transport=transport) as client:
                await asyncio.sleep(0)
                await client.post("https://test/")

    await asyncio.gather(call(2, "interview_report"), call(7, "jd_ocr"))
    rows = list(ledger.scalars(select(AIUsage)))
    assert {(r.user_id, r.feature) for r in rows} == {(2, "interview_report"), (7, "jd_ocr")}
    assert len({r.request_id for r in rows}) == 2
    assert all(r.cached_tokens == 20 for r in rows)
