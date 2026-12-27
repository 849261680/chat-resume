"""Check high-confidence rewriting mistakes before preview and execution."""

import re
import unicodedata
from typing import Any

from .shared import find_item

REVIEW_ERRORS = {
    "internal_reason": "只说明简历中的事实、改动和求职价值，不提内部检查或工具。",
    "declined": "用户已拒绝修改这条经历。保留原文，本轮不要重试或追问。",
    "numbers": "保留原文数字、量级和单位，不能擅自换算。无法改善时保留原文。",
    "unsupported": "该经历缺少新增事实的依据。去掉推断，分句陈述已有成果和独立动作，不推测受众、用途或因果。必要时用 ask_user 核实。",
    "misleading_reason": "理由说成果前置，但量化成果仍在后半句。先写结果，再交代方法，确保理由和实际改动相符。",
    "no_gain": "这处修改没有实质提升。突出已有的相关成果或保留原文，不要反复换词。",
}

# Match concepts across languages without treating the job description as evidence.
_CLAIMS = [
    r"\b(?:to help|enabling|allowing)\b|从而帮助|以便",
    r"台账|台帐|ledger",
    r"流程|workflow|process(?:es)?\b",
    r"下降|降低|降至|降到|减少|缩短|\b(?:reduc(?:ed|ing)|cut(?:ting)?|decreased|fell)\b",
    r"提高|提升|增加|增长|\b(?:increased|boosted|grew)\b",
    r"建议|对策|\brecommend(?:ation)?s?\b",
    r"a\s*/\s*b|分流实验",
    r"主导|带领|牵头|\b(?:led|spearheaded|headed)\b",
    r"索引优化|优化索引|index optimiz",
    r"kubernetes|\bk8s\b",
    *(rf"(?<![a-z]){term}(?![a-z])" for term in
      ("mysql", "redis", "kafka", "python", "sql", "tableau", "excel")),
]
# Capture recipients introduced by the proposed bullet, including qualified teams.
_AUDIENCE = re.compile(
    r"\b(?:for|to|with|by|help|helped|helping|enabled|supporting)\s+(?:(?:the|our|a)\s+)?"
    r"((?:[a-z-]+\s+){0,2}(?:teams?|managers?|leadership|executives?|stakeholders?|customers?|clients?|users?))\b"
    r"|(?:为|供|面向|帮助|向)(?:了)?([\u4e00-\u9fff]{0,5}?(?:团队|管理层|经理|高管|客户|用户|同事))"
)
_METRIC = re.compile(r"(?<![a-z0-9])\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|万|亿|千|[kmb]\b)?")
_UNITS = (
    r"小时|(?<![a-z])(?:hours?|hrs?|h)\b", r"分钟|(?<![a-z])(?:minutes?|mins?)\b", r"毫秒|ms\b",
    r"\d\s*天|\bdays?\b", r"\d\s*万?元|人民币", r"\$|usd\b",
)
_FILLER = re.compile(r"积极|主要|高效|认真|工作$|\b(?:actively|successfully|effectively)\b")
_UNCERTAIN = re.compile(
    r"\?|没有|没做|不确定|未曾|并未|不要|假设|例如|删去|去掉|删除|移除|岗位要求|职位描述|"
    r"\b(?:no|not|never|remove|omit|delete|didn't|don't|without|if|example|jd|job description)\b"
)


def _normalize(text: str) -> str:
    """Normalize width and case for comparisons only."""
    return unicodedata.normalize("NFKC", text).casefold()


def _affirmations(text: str) -> str:
    """Ignore questions, denials and pasted job requirements."""
    message = re.split(r"【目标岗位|(?:^|\n)(?:jd|job description)\s*:", text)[0]
    return "\n".join(line for line in message.splitlines() if not _UNCERTAIN.search(line))


def _unverified_audience(after: str, evidence: str) -> bool:
    """Check named beneficiaries against evidence for this bullet only."""
    for match in _AUDIENCE.finditer(after):
        recipient = match.group(1) or match.group(2)
        if recipient not in evidence:
            return True
    return False


def _unverified_joint_impact(before: str, after: str, user: str) -> bool:
    """Avoid joining separate actions to a metric with a newly inferred causal link."""
    attribution = r"\b(?:by|after|through) [a-z]+ing\b[^.;]*\band [a-z]+ing\b|通过[^。；]+(?:和|与|并)"
    if not _METRIC.search(before) or not re.search(attribution, after):
        return False
    combined = r"\b(?:both|together)\b[^.!?\n]{0,45}\b(?:cut|reduced|saved|increased|contributed|led)\b|共同(?:作用|降低|减少|提升|促成)"
    return not re.search(attribution, before) and not re.search(combined, user)


def _metrics(text: str) -> set[str]:
    """Keep magnitude and percentage markers while ignoring number grouping."""
    return {re.sub(r"[\s,]", "", m) for m in _METRIC.findall(text)}


def _metric_error(before: str, after: str, user: str) -> str | None:
    """Check metric loss, additions, unit changes and inverted comparisons."""
    original, proposed = _metrics(before), _metrics(after)
    if proposed - original - _metrics(user):
        return "numbers" if original else "unsupported"
    if not original:
        return None
    removed = original - proposed
    if removed and removed <= _metrics(user) and re.search(r"改为|更正|改成|correct|replace", user):
        return None
    if removed:
        return "numbers"
    if any(re.search(unit, before) and not re.search(unit, after) for unit in _UNITS):
        return "numbers"
    if len(original) == 2 and re.search(r"\bfrom\b|从", before):
        first = _METRIC.search(before)
        changed = _METRIC.search(after)
        if first and changed and _metrics(first.group()) != _metrics(changed.group()):
            return "numbers"
    return None


def _cosmetic(before: str, after: str) -> bool:
    """Ignore punctuation and common verb swaps, preserving meaningful reordering."""
    left, right = _core(before), _core(after)
    if left == right:
        return True
    if not re.match(r"^(?:reduced|cut)\b", before) or not re.match(r"^(?:reduced|cut)\b", after):
        return False
    return sorted(re.findall(r"\w+", before)[1:]) == sorted(re.findall(r"\w+", after)[1:])


def _core(text: str) -> str:
    """Compare content independent of cosmetic additions."""
    text = re.sub(r"\b(?:investigat|analy[sz])(e[ds]?|ing)\b", r"analyz\1", text)
    text = re.sub(r"\b(?:reduced|cut)\b", "cut", text)
    text = re.sub(r"调查|研究", "分析", text)
    words = re.sub(r"[^\w\s]", "", text).strip()
    return re.sub(r"\s", "", _FILLER.sub("", words))


def bullet_target(edit: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Scope correction feedback to one entry even if bullet IDs repeat."""
    return edit.get("section"), edit.get("item_id"), edit.get("bullet_id")


def has_late_result(text: str) -> bool:
    """Locate quantified changes separately from unrelated counts in the first clause."""
    change = r"下降|降低|降至|降到|减少|缩短|节省|提高|提升|增加|增长|\b(?:reduced|cut|decreased|fell|saved|increased|boosted|grew)\b"
    clauses = re.split(r"(?<!\d),|,(?!\d)|[;。！？]|\.\s|\n", _normalize(text))
    for index, clause in enumerate(clauses):
        if _METRIC.search(clause) and re.search(change, clause):
            return index > 0
    return False


def _misleading_reason(after: str, reason: str) -> bool:
    """Flag a claimed metric-first rewrite when the first clause still lacks a figure."""
    if not re.search(r"前置|放在开头|lead(?:ing)? with (?:the )?(?:result|metric|number)", reason):
        return False
    first = _METRIC.search(after)
    return has_late_result(after) or bool(first and re.search(r"[,;。]|\.\s", after[:first.start()]))


def review_bullet(edit: dict[str, Any], context: dict[str, Any]) -> str | None:
    """Compare the proposed change only with the selected bullet and user evidence."""
    if bullet_target(edit) in context.get("declined_bullets", ()):
        return "declined"
    section, item_id, bullet_id = bullet_target(edit)
    items, index = find_item(context.get("resume_content") or {}, section, item_id)
    if items is None or index is None:
        return None
    bullets = items[index].get("highlights") or []
    if not isinstance(bullets, list):
        return None
    source = next((b.get("text") for b in bullets if isinstance(b, dict) and str(b.get("id")) == str(bullet_id)), None)
    if not isinstance(source, str) or not isinstance(edit["text"], str) or source.strip() == edit["text"].strip():
        return None  # Preserve existing invalid-target and exact duplicate errors.
    before, after = _normalize(source), _normalize(edit["text"])
    feedback = context.get("edit_feedback") or ""
    if context.get("feedback_target") != bullet_target(edit):
        feedback = ""
    user = _affirmations(_normalize(f"{context.get('user_message', '')}\n{feedback}"))
    issue = _metric_error(before, after, user)
    if issue:
        return issue
    if _cosmetic(before, after) and not re.search(r"标点|大小写|格式|punctuation|capitaliz|formatting", user):
        return "no_gain"
    reason = _normalize(str(edit.get("reason") or ""))
    if re.search(r"\bthe (?:review )?tool (?:flagged|reported|noted)\b|\bupdate_bullet\b|工具(?:提示|反馈|指出)|质量门禁", reason):
        return "internal_reason"
    if _misleading_reason(after, reason):
        return "misleading_reason"
    evidence = f"{before}\n{user}"
    if _unverified_audience(after, evidence) or _unverified_joint_impact(before, after, user):
        return "unsupported"
    if any(re.search(c, after) and not re.search(c, evidence) for c in _CLAIMS):
        return "unsupported"
    return None
