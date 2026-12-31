"""共享报告生成、复用和历史展示的有效性判断。"""

import re
from typing import Any

from app.services.errors import ServiceError


class ReportGenerationError(ServiceError):
    """模型未返回可用评估，允许用户重试。"""


def is_english(language: str) -> bool:
    """识别英文面试及其地区变体。"""
    return language.lower().replace("_", "-").split("-")[0] == "en"


def is_placeholder(evaluation: Any) -> bool:
    """识别旧版解析失败时写入的逐题占位点评。"""
    return isinstance(evaluation, dict) and evaluation.get("summary") == (
        "已记录本轮问答，但模型返回的逐题点评格式不完整。"
    )


def usable_report(data: Any, language: str, *, cached: bool = True) -> bool:
    """兼容历史纯摘要，排除旧版伪评级和错误语言的报告。"""
    if not isinstance(data, dict):
        return False
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return False
    verdict = data.get("candidate_verdict")
    if isinstance(verdict, dict) and verdict.get("reason") == (
        "模型没有返回可验证的结构化评估，当前只能基于已保存问答给出保守建议。"
    ):
        return False
    if is_english(language):
        if not re.search("[a-zA-Z]", summary) or re.search("[一-鿿]", summary):
            return False
    elif not re.search("[一-鿿]", summary):
        return False
    if cached and set(data) == {"summary"}:
        return True
    # Older reports may contain only strengths and weaknesses with no verdict.
    empty_verdict = {"level": "", "label": "", "reason": ""}
    texts: list[Any] = [data.get("summary")]
    if "candidate_verdict" in data and not (cached and verdict == empty_verdict):
        if not isinstance(verdict, dict) or verdict.get("level") not in ("strong", "borderline", "risky"):
            return False
        texts.extend([verdict.get("label"), verdict.get("reason")])
    for field in ("strengths", "weaknesses"):
        items = data.get(field)
        if not isinstance(items, list) or not items:
            return False
        texts.extend(items)
    if not all(isinstance(text, str) and text.strip() for text in texts):
        return False
    if is_english(language):
        return not re.search("[一-鿿]", " ".join(texts))
    return True
