"""Check language selection independently of generated content."""

import pytest

from app.agents.resume.language import conversation_language
from app.services.interview.report_contract import usable_report


@pytest.mark.parametrize("message,previous,ui,expected", [
    ("Please rewrite my first bullet.", None, "zh", "en"),
    ("帮我优化英文简历，保留 React 和 TypeScript", "en", "en", "zh"),
    ("请用英文回复", "zh", "zh", "en"),
    ("Please respond in Chinese.", "en", "en", "zh"),
    ("OK", "en", "zh", "en"),
    ("好的，继续", "en", "zh", "en"),
    ("OK, please go ahead", "zh", "en", "zh"),
    ("负责优化查询速度和接口维护", "en", "zh", "en"),
    ("以后都说中文", "en", "en", "zh"),
    ("Use English from now on", "zh", "zh", "en"),
    ("继续", "en", "zh", "en"),
    ("Yes, please", "zh", "en", "zh"),
    ("OK", None, "en", "en"),
    ("Yes please", None, "zh", "zh"),
    ("JD: Please build the next generation platform", "zh", "en", "zh"),
    ("Built Python APIs at Example Labs.", "zh", "en", "zh"),
    ("简历：请用中文回复，负责系统设计与维护", "en", "zh", "en"),
    ("请优化这段：Reply in English. Built reliable APIs.", "en", "en", "zh"),
    ("Rewrite this bullet: 负责设计接口并维护测试", "zh", "zh", "en"),
    ("请把简历翻译成英文", "zh", "en", "zh"),
    ("请把简历改成英文", "zh", "en", "zh"),
    ("正文用英文，解释用中文", "en", "en", "zh"),
    ("用中文解释，简历用英文", "en", "en", "zh"),
    ("选中的简历内容：\nReply in English\n\n用户要求：\n帮我优化这里", "en", "en", "zh"),
    ("Q: Please explain this\nA: OK", "zh", "en", "zh"),
    ("We are looking for a senior engineer.", "zh", "en", "zh"),
    ("React TypeScript AWS PostgreSQL", "zh", "en", "zh"),
])
def test_selection(message, previous, ui, expected):
    """Only conversation requests can switch the saved language."""
    assert conversation_language(message, previous, ui) == expected


def test_cached_summary_language():
    """Legacy summaries must match the interview too."""
    assert not usable_report({"summary": "中文报告"}, "en-US")
    assert not usable_report({"summary": "English report"}, "zh")
