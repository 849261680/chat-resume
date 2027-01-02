"""Exercise the production resume entry point with the SDK as the only runner."""
import pytest
from app.agents.resume.agent import ResumeAgent
from evals.run_local import GuardrailRejectModel


@pytest.mark.asyncio
async def test_native_sdk_guardrail_recovery():
    """An invalid tool call must be rejected without editing the resume."""
    model = GuardrailRejectModel()
    agent = ResumeAgent(sdk_model=model)
    resume = {"summary": {"text": "original"}}
    reply = await agent.optimize("优化", resume)
    assert model.calls == 2
    assert not reply["tool_calls"][0]["success"]
    assert reply["content"] == "工具参数已被拦截。"
    assert resume["summary"]["text"] == "original"


@pytest.mark.asyncio
async def test_no_approval_no_write():
    """An invocation cannot bypass the SDK decision when review is required."""
    import asyncio
    from app.agents.resume.run_lifecycle import ResumeRunLifecycle
    from app.agents.resume.tool_execution import ResumeToolExecutionStage

    agent = ResumeAgent()
    resume = {"summary": {"text": "original"}}
    review = asyncio.Queue()
    review.put_nowait(True)
    with pytest.raises(RuntimeError, match="approval"):
        await ResumeToolExecutionStage().execute_tool_result(
            agent=agent.definition, run_id="check", call_id="unapproved", tool_name="update_summary",
            tool_input={"text": "rewrite", "reason": "test"}, context={"resume_content": resume},
            confirmation_queue=review, event_queue=None, event_callback=None, executed_tools=[],
            stream_state=ResumeRunLifecycle.new_stream_state(),
        )
    assert review.qsize() == 1
    assert resume["summary"]["text"] == "original"


@pytest.mark.asyncio
async def test_split_claim_retries_without_publishing_a_false_edit():
    """A provider can split the edit claim between arbitrary SDK deltas."""
    from evals.run_local import ScriptedModel, text_message

    class SplitModel(ScriptedModel):
        """Split the first answer at the transport boundary."""
        async def stream_response(self, *args, **kwargs):
            """Emit the original final response with multiple matching deltas."""
            async for raw in super().stream_response(*args, **kwargs):
                if raw.type == "response.output_text.delta" and self.calls == 1:
                    for part in ("已", "优", "化了这段经历。"):
                        yield raw.model_copy(update={"delta": part})
                else:
                    yield raw

    model = SplitModel([text_message("已优化了这段经历。"), text_message("请补充具体经历。")])
    agent = ResumeAgent(sdk_model=model)
    events = [e async for e in agent.optimize_stream("优化", {})]
    assert model.calls == 2
    assert "".join(e.get("content", "") for e in events) == "请补充具体经历。"


def test_history_preserves_failed_tool_and_excludes_internal_messages():
    """A failed edit must never be replayed as a completed action."""
    from app.agents.resume.message_conversion import resume_chat_history_to_messages

    items = resume_chat_history_to_messages([
        {"role": "assistant", "content": "secret", "metadata": {"internal_only": True}},
        {"role": "assistant", "content": "", "stream_events": [
            {"type": "tool_call", "toolId": "update_bullet", "callId": "a"},
            {"type": "tool_call_failed", "callId": "a"},
        ]},
    ])
    assert len(items) == 2
    assert "失败" in str(items[1].get("output"))
