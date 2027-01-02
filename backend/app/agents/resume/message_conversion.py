"""将已保存的简历对话还原为 SDK 原生输入，过滤内部事件和孤立工具记录。"""
import json
from typing import Any, cast
from agents.items import TResponseInputItem


def _internal(item: dict[str, Any]) -> bool:
    """排除持久化消息和事件里的内部标记。"""
    metadata = item.get("metadata")
    return bool(item.get("internal_only") or isinstance(metadata, dict) and metadata.get("internal_only"))


def resume_chat_history_to_messages(history: list[dict[str, Any]]) -> list[TResponseInputItem]:
    """只回放用户可见的消息和有结果的工具调用。"""
    items: list[dict[str, Any]] = []
    for item in history:
        role = item.get("role")
        if role not in ("user", "assistant") or _internal(item):
            continue
        content = str(item.get("content") or "")
        tools = _tool_items(item.get("stream_events")) if role == "assistant" else []
        if content or not tools:
            items.append({"role": role, "content": content})
        items.extend(tools)
    return cast(list[TResponseInputItem], items)


def _tool_items(events: Any) -> list[dict[str, Any]]:
    """同一调用的确认与最终结果只写一次，优先保留最终结果。"""
    if not isinstance(events, list):
        return []
    calls, outputs = {}, {}
    for event in events:
        if not isinstance(event, dict) or _internal(event):
            continue
        key = _event_call_id(event)
        if event.get("type") == "tool_call" and key and _event_tool_name(event):
            calls[key] = event
        elif event.get("type") in ("tool_result", "tool_confirmed", "tool_rejected", "tool_call_failed"):
            outputs[key] = _tool_result_text(event)
    items = []
    for key, call in calls.items():
        if key in outputs:
            items.append({"type": "function_call", "call_id": key, "name": _event_tool_name(call),
                          "arguments": json.dumps(_event_tool_input(call), ensure_ascii=False)})
            items.append({"type": "function_call_output", "call_id": key, "output": outputs[key]})
    return items


def _event_call_id(event: dict[str, Any]) -> str:
    """用于读取工具调用 id。"""
    return str(event.get("callId") or event.get("call_id") or "")


def _event_tool_name(event: dict[str, Any]) -> str:
    """用于读取工具名。"""
    raw_name = event.get("toolId") or event.get("tool_id") or event.get("toolName") or event.get("tool_name")
    tool_name = str(raw_name or "")
    aliases = {
        "更新记忆": "update_memory",
        "读取记忆": "read_memory",
        "优化要点": "update_bullet",
        "新增要点": "add_bullet",
        "删除要点": "remove_bullet",
    }
    return aliases.get(tool_name, tool_name)


def _event_tool_input(event: dict[str, Any]) -> dict[str, Any]:
    """用于读取工具输入参数。"""
    value = event.get("toolInput") or event.get("tool_input")
    return value if isinstance(value, dict) else {}


def _tool_result_text(event: dict[str, Any]) -> str:
    """用于把工具结果事件转成模型可读文本。"""
    message = event.get("displayMessage") or event.get("display_message")
    if isinstance(message, str) and message:
        return message
    if event.get("type") == "tool_confirmed":
        return "工具调用已确认并执行。"
    if event.get("type") == "tool_rejected":
        return "工具调用被用户拒绝。"
    if event.get("type") == "tool_call_failed":
        return "工具调用失败。"
    return "工具调用已完成。"
