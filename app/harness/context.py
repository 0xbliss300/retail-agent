"""为单次模型调用构建窗口，完整历史仍由会话存储保存。"""

import json
from typing import Any

from app.harness.order_selection import CANCEL_SELECTION

# 一次模型调用最多带多少条消息（含系统提示）。
MAX_CONTEXT_MESSAGES = 24
# 消息和工具定义序列化后合计的 UTF-8 字节上限。
MAX_CONTEXT_BYTES = 32 * 1024
# 单条工具结果的最大字符数；超出部分截断并标记。
MAX_TOOL_RESULT_CHARS = 1200
TRIM_NOTICE = "更早的 {count} 条对话记录已省略；业务结果以工具返回和数据库为准。"
TRUNCATED_SUFFIX = "…[内容已截断]"


class ContextBudgetExceeded(ValueError):
    """系统提示、本轮消息和工具定义已经超出预算。"""

    def __init__(self, message_count: int, request_bytes: int) -> None:
        super().__init__("本轮必需的上下文超出预算")
        self.message_count = message_count
        self.request_bytes = request_bytes


def _truncate_tool_results(
    messages: list[dict[str, Any]],
    max_chars: int,
) -> tuple[list[dict[str, Any]], int]:
    """复制消息并截断过长的工具结果，不修改入参。"""
    result: list[dict[str, Any]] = []
    truncated = 0
    for message in messages:
        if CANCEL_SELECTION in message:
            message = {key: value for key, value in message.items() if key != CANCEL_SELECTION}
        content = message.get("content")
        if (
            message.get("role") == "tool"
            and isinstance(content, str)
            and len(content) > max_chars
        ):
            message = {**message, "content": content[:max_chars] + TRUNCATED_SUFFIX}
            truncated += 1
        result.append(message)
    return result, truncated


def _extend_system(messages: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    if not messages:
        return [{"role": "system", "content": text}]
    last = messages[-1]
    return [*messages[:-1], {**last, "content": f"{last.get('content') or ''}\n\n{text}".strip()}]


def _request_bytes(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    payload = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False, separators=(",", ":"))
    return len(payload.encode("utf-8"))


def build_context(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    user_index: int,
    last_queried_order_id: str | None = None,
    system_addendum: str | None = None,
    max_messages: int = MAX_CONTEXT_MESSAGES,
    max_bytes: int = MAX_CONTEXT_BYTES,
    max_tool_chars: int = MAX_TOOL_RESULT_CHARS,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """先放本轮完整消息，再按预算保留最近的连续历史轮次。"""
    head = 0
    while head < user_index and messages[head].get("role") == "system":
        head += 1
    system = messages[:head]
    if system_addendum:
        system = _extend_system(system, system_addendum)
    if last_queried_order_id:
        order_id = json.dumps(last_queried_order_id, ensure_ascii=False)
        system = _extend_system(
            system,
            f"本轮开始时，最近一次成功查询的订单号是 {order_id}。"
            "用户明确指刚才查过的订单时，可用该订单号发起只读查询。"
            "用户本轮给出订单号时，以本轮给出的为准。指代不清时，先请用户明确订单号。",
        )

    body, truncated = _truncate_tool_results(messages[user_index:], max_tool_chars)
    request_bytes = _request_bytes(system + body, tools)
    if len(system) + len(body) > max_messages or request_bytes > max_bytes:
        raise ContextBudgetExceeded(len(system) + len(body), request_bytes)

    turn_starts = [index for index in range(head, user_index) if messages[index].get("role") == "user"]
    start = user_index
    kept_turns = 0
    for turn_start in reversed(turn_starts):
        if len(system) + len(body) + start - turn_start > max_messages:
            break
        turn, turn_truncated = _truncate_tool_results(messages[turn_start:start], max_tool_chars)
        candidate_bytes = _request_bytes(system + turn + body, tools)
        if candidate_bytes > max_bytes:
            break
        body = turn + body
        request_bytes = candidate_bytes
        truncated += turn_truncated
        kept_turns += 1
        start = turn_start

    dropped = start - head
    if dropped:
        # 提示也占预算，空间不足时仍保留已选中的完整轮次。
        with_notice = _extend_system(system, TRIM_NOTICE.format(count=dropped))
        notice_bytes = _request_bytes(with_notice + body, tools)
        if len(with_notice) + len(body) <= max_messages and notice_bytes <= max_bytes:
            system = with_notice
            request_bytes = notice_bytes

    window = system + body
    return window, {
        "before": len(messages),
        "after": len(window),
        "dropped": dropped,
        "dropped_turns": len(turn_starts) - kept_turns,
        "truncated": truncated,
        "request_bytes": request_bytes,
        "max_bytes": max_bytes,
    }
