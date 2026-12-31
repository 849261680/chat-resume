"""First analysis should propose a grounded edit before follow-up questions."""

from dataclasses import replace

from app.services.agent.resume_agent_run import ResumeAgentStreamInput


def test_first_analysis_keeps_history_short_and_requests_a_tool():
    """Only the model receives the first-run guidance."""
    ordinary = ResumeAgentStreamInput(message="Review my resume", resume_id=1, user_id=1, request_id=None)
    first = replace(ordinary, client_request_id="ai_first_analysis", locale="en")
    assert "Reply in English" in first.agent_message()
    assert "Reply in Chinese" in replace(first, locale="zh").agent_message()
    cross = replace(first, conversation_locale="zh")
    assert "Reply in Chinese" in cross.agent_message()
    assert "Preserve the original language" in cross.agent_message()
    assert first.message == "Review my resume"
    assert "before asking" in first.agent_message()
    assert "update_bullet" in first.agent_message()
    assert "FIRST clause" in first.agent_message()
    assert "ask_user" in first.agent_message()
    assert "No questions or tools" in first.agent_message()
    assert "reason" in first.agent_message()
    assert ordinary.agent_message() == first.message
