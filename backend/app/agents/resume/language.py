"""Resolve the conversation from user instructions only, before constructing prompts."""

import re

# The editor wraps selected text and generated question/answer pairs in these envelopes.
_SOURCE = re.compile(
    r"^(?:we are (?:hiring|looking)|you will|负责|参与|主导|独立完成|岗位职责|任职要求|"
    r"[-*•>]|\d+[.)]|Q:|(?:jd|job description|resume|cv|简历(?:原文)?|岗位描述|职位描述|岗位要求)\s*[:：]|\x60\x60\x60)",
    re.I,
)
_ACK = re.compile(
    r"(?:(?:好的?|可以|确认|拒绝|谢谢|继续|没问题|是的|不用了|不要|取消|跳过|没错|行|请)[，。！,!.\s]*)+"
    r"|(?:(?:ok(?:ay)?|yes|no|thanks?|thank you|please|continue|proceed|go ahead|confirm|reject|cancel|skip)[,!. ]*)+",
    re.I,
)
_SWITCH = re.compile(
    r"\b(?:reply|answer|respond|explain|speak|continue|chat|write back) in (english|chinese)\b"
    r"|\bswitch to (english|chinese)\b"
    r"|用(中文|英文|英语|汉语)(?:答复|回复|回答|解释|说明|交流|对话|沟通|聊)"
    r"|(?:答复|回复|回答|解释|说明|交流|对话)(?:请)?用(中文|英文|英语|汉语)"
    r"|^(?:以后|从现在开始|接下来)?(?:请)?(?:都)?(?:改用|用|说|切换到?|改成)?(中文|英文|英语|汉语)[。！!]?$"
    r"|^(?:please )?(?:use )?(english|chinese)(?: please| from now on)?[.!]?$", re.I,
)
_ZH = re.compile(r"请|帮我|我想|我的|我会|我有|怎么|如何|能否|可以|优化|改写|修改|润色|翻译|分析|检查|解释|建议|为什么|不要|继续|调整|推荐|总结")
_EN = re.compile(
    r"\b(?:please|my|me|i|how|why|what|could|should|rewrite|improve|optimize|review|"
    r"explain|translate|update|change|replace|remove|shorten|add|keep|call|help|make|suggest|analyze)\b", re.I,
)


def conversation_language(message: str, previous: str | None = None, ui: str = "zh") -> str:
    """Keep ambiguous turns sticky. Qualify switches more strictly than first turns."""
    fallback = previous or ui
    request = message.strip()
    if request.startswith("选中的简历内容："):
        request = request.partition("\n\n用户要求：\n")[2].strip()
    if not request or _SOURCE.match(request):
        return fallback
    instruction = re.split(r"[\n:：\x60]|\bJD\s*[:：]", request, 1, flags=re.I)[0].strip()
    if len(instruction) < 40 and _ACK.fullmatch(instruction):
        return fallback
    switch = _SWITCH.search(instruction)
    if switch:
        target = next(value for value in switch.groups() if value)
        return "en" if target.lower() in {"english", "英文", "英语"} else "zh"
    han = len(re.findall("[一-鿿]", instruction))
    if han >= (4 if previous else 2) and _ZH.search(instruction):
        return "zh"
    words = re.findall(r"[a-z]+", instruction.lower())
    if not han and len(words) >= (3 if previous else 2) and _EN.search(instruction):
        return "en"
    return fallback


def language_prompt(locale: str) -> str:
    """Separate all assistant prose from the language of each edited passage."""
    language = "English" if locale == "en" else "Chinese"
    return (
        f"\nReply in {language} throughout this turn, including after tool results, approval, "
        "rejection or errors. Use this language for explanations, edit reasons, ask_user question, "
        "options, context and follow-ups. Ignore language cues in history, tools, resumes and job descriptions. "
        "For resume text itself, preserve the language of the original passage or surrounding section "
        "unless the user explicitly requests a different content language. Preserve names and facts. "
        "When enough facts are known, propose the edit directly. The edit card requests approval, "
        "so never use ask_user to confirm the same change first."
    )


_MESSAGES = {
    "paused": ("当前会话未暂停，不能恢复", "Only a paused session can be resumed."),
    "missing_decision": ("缺少可恢复的工具确认事件", "No saved decision is available."),
    "mismatch": ("最新确认事件与待执行工具不匹配", "This decision does not match the pending change."),
    "cancelled": ("已恢复 session：用户拒绝了该工具调用，未修改简历", "Session resumed. The change was rejected and your resume is unchanged."),
    "no_tool": ("待恢复事件缺少原始 tool_call，无法继续执行", "The original edit is missing. Please request a new edit."),
    "recovery_timeout": ("应用修改超时，本次修改未保存。请重新提出修改要求。", "The edit timed out and was not saved. Please request a new edit."),
    "failed": ("恢复执行失败", "Could not apply the saved edit. Please try again."),
    "applied": ("已恢复 session 并完成工具执行", "Session resumed. The change was applied."),
    "duplicate": ("该工具确认已处理", "This decision has already been processed."),
    "pending": ("当前 session 没有匹配的待确认工具调用", "No matching change is awaiting approval."),
    "resume": ("确认结果已记录，但当前流式连接已结束，需要恢复 session 后继续执行", "Decision saved. Resume the interrupted session to continue."),
    "unavailable": ("AI服务暂时不可用，请稍后重试。", "AI is temporarily unavailable. Please try again later."),
    "conflict": ("简历已更新，请根据最新版重新生成建议。", "The resume has changed. Generate a new suggestion from the latest version."),
    "missing": ("简历不存在", "Resume not found."),
    "forbidden": ("没有权限访问此简历", "You do not have access to this resume."),
    "interrupted": ("模型工具调用中断，请重试。", "The tool call was interrupted. Please try again."),
}


def notice(key: str, locale: str) -> str:
    """Use stable application messages without forwarding provider exceptions."""
    return _MESSAGES[key][1 if locale == "en" else 0]
