"""会话消息与模型、工具之间的执行循环。

``_execute`` 是唯一的执行内核：确认拦截、域外闸门、预算、上下文裁剪、
模型调用、工具消息配对、确定性回复和 Trace 都只在这里实现一次。
``run_agent`` 与 ``stream_agent`` 只是同一个内核的两种输出通道，
流式负责实时吐出 token，非流式负责取回最终回复。
"""

import json
import os
from collections.abc import Callable, Generator
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from openai import APIError

from app.agent.confirmation_intent import (
    APPROVAL_COMMANDS,
    classify_confirmation_intent,
    confirmation_command,
    targeted_approval,
)
from app.agent.logistics_intent import (
    logistics_query_amount_cents,
    logistics_query_candidate_number,
    logistics_query_order_id,
)
from app.agent.model_client import request_model, stream_model
from app.agent.prompts import PENDING_QUESTION_PROMPT, READ_ONLY_PROMPT
from app.agent.scope import SCOPE_REFUSAL, off_topic_reason
from app.business.service import (
    approve_cancel_confirmation,
    approve_refund_confirmation,
    approve_withdraw_confirmation,
    check_cancel_eligibility,
)
from app.business.tools import TOOLS
from app.harness.budget import (
    TIME_BUDGET_ANSWER,
    TOOL_BUDGET_ANSWER,
    ExecutionBudget,
)
from app.harness.confirmation import load_active_confirmation, note_order_switch, reject_confirmation
from app.harness.context import MAX_CONTEXT_BYTES, ContextBudgetExceeded, build_context
from app.harness.order_selection import (
    asks_cancel_eligibility,
    cancel_amount_cents,
    mentions_other_order,
    order_reference,
    selected_order,
)
from app.harness.recovery import READ_ONLY_TOOLS
from app.harness.tool_executor import (
    LOAD_TOOL,
    PENDING_QUESTION_TOOLS,
    PENDING_TOOL_NOT_ALLOWED,
    execute_tool,
)
from app.harness.tool_permissions import classify_action_request, resolve_order_focus, resolve_turn_intent
from app.observability.tracing import emit_trace, new_run_id

TURN_TOOL_NAMES = {
    "read_only": READ_ONLY_TOOLS,
    "pending_question": PENDING_QUESTION_TOOLS,
    "refund_eligibility": {"check_refund_eligibility", "get_policy"},
    "refund_apply": READ_ONLY_TOOLS | {"prepare_refund_confirmation"},
    "refund_withdraw": READ_ONLY_TOOLS | {"withdraw_refund"},
    "cancel_by_amount": READ_ONLY_TOOLS,
}
READ_ONLY_AMOUNT_TOOL = deepcopy(next(t for t in TOOLS if t["function"]["name"] == "find_orders_by_amount"))
READ_ONLY_AMOUNT_TOOL["function"]["description"] = "按实付金额精确查找本人的订单。"
for field in ("purpose", "reason"):
    del READ_ONLY_AMOUNT_TOOL["function"]["parameters"]["properties"][field]

LOAD_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": LOAD_TOOL,
        "description": "按订单号取消时，先单独请求加载 cancel_order。加载成功后下一次才能调用。",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string", "enum": ["cancel_order"]}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}


def _turn_tools(intent: str, *, cancel_loaded: bool) -> list[dict]:
    if intent == "cancel_by_id":
        names = READ_ONLY_TOOLS | ({"cancel_order"} if cancel_loaded else {LOAD_TOOL})
    else:
        names = TURN_TOOL_NAMES[intent]
    tools = []
    for tool in TOOLS:
        name = tool["function"]["name"]
        if name in names:
            if name == "find_orders_by_amount" and intent != "cancel_by_amount":
                tool = READ_ONLY_AMOUNT_TOOL
            tools.append(tool)
    if LOAD_TOOL in names:
        tools.append(LOAD_TOOL_SCHEMA)
    return tools


CONTEXT_BUDGET_ANSWER = "本轮上下文超出处理上限。请缩短输入，或把查询分成几次再试。"
STEP_BUDGET_ANSWER = "本轮已达到执行步数上限，暂未能汇总结果。"
STEP_SUMMARY_PROMPT = (
    "本轮工具执行已结束。请直接回答用户的问题，仅依据本轮已返回的工具结果。"
    "如有尚未查询、尚未完成或无法确认的事项，请明确指出。"
    "查过但暂无物流记录的订单应说明暂无记录。不要猜测结果或承诺继续执行。"
)


@dataclass
class ConversationState:
    """跨轮保留的订单选择和指代状态。"""

    cancel_selection: dict | None = None
    last_queried_order_id: str | None = None
    pending_clarification: dict | None = None
    logistics_candidate_order_ids: list[str] | None = None

    def discard_finished_clarification(self, active: dict | None) -> None:
        clarification = self.pending_clarification
        if clarification is not None and (
            active is None or active["status"] != "pending"
            or active["confirmation_id"] != clarification["confirmation_id"]
        ):
            self.pending_clarification = None


def create_messages(system_prompt: str) -> list:
    """每段新对话创建独立的消息列表。"""
    return [{"role": "system", "content": system_prompt}]


TOOL_FAILURE_ANSWERS = {
    "TOOL_TIMEOUT": (
        "本次工具调用超时，结果未确认。请稍后重试；"
        "如果涉及取消或退款，请先查询订单和退款状态，不要重复提交。"
    ),
    "TOOL_BUSY": "当前数据库繁忙，本次操作未完成。请稍后重试。",
    "TOOL_ERROR": "工具执行失败，本次操作未完成。请稍后重试。",
    "ORDER_SELECTION_MISMATCH": "查询的订单号与按金额找到的订单不一致。请核对后提供订单号。",
    "ACTION_ORDER_MISMATCH": "操作订单号与本轮指定的订单不一致，本次未执行。请核对订单号。",
}


def _tool_failure_answer(result: dict) -> str | None:
    """只处理工具执行边界错误；业务拒绝仍交给模型解释。"""
    return TOOL_FAILURE_ANSWERS.get(result.get("error"))


def _single_tool_failure_answer(tool_calls: list, tool_results: list) -> str | None:
    """单个工具失败时直接给出确定性回复，避免模型编造成功结果。"""
    if len(tool_calls) != 1 or len(tool_results) != 1:
        return None
    return _tool_failure_answer(tool_results[0])


def _order_lookup_answer(result: dict) -> str:
    yuan, cents = divmod(result["paid_amount_cents"], 100)
    amount = f"{yuan}.{cents:02d}元" if cents else f"{yuan}元"
    orders = result["orders"]
    if not orders:
        if result["offset"]:
            return f"{amount}的订单候选已显示完。你可以告诉我其中一个订单号。"
        return f"没有找到实付{amount}的本人订单。请核对金额，或提供订单号。"

    if "cancel_reason" in result:
        candidates = "\n".join(
            f"{index}. {order['order_id']}（付款时间：{order['paid_at'] or '未记录'}）"
            for index, order in enumerate(orders, start=1)
        )
        more = "你也可以说“看更多”查看下一页。" if result["has_more"] else ""
        return (
            f"实付{amount}的订单候选如下。请回复订单号或“选第二笔”等序号，"
            f"也可以先询问取消政策，或回复“算了”退出选择。{more}\n{candidates}"
        )

    candidates = "\n".join(
        f"{index}. {order['order_id']}（付款时间：{order['paid_at'] or '未记录'}）"
        for index, order in enumerate(orders, start=1)
    )
    answer = (
        f"实付{amount}的订单候选如下。请选择要查询物流的订单号，"
        f"也可以说“查第一笔的物流”。\n{candidates}"
    )
    if result["has_more"]:
        answer += "\n还有其他候选，你也可以说“看更多”。"
    return answer


def _confirmation_answer(record: dict) -> str:
    if record.get("tool") == "cancel_order":
        return (
            f"{record['summary']}\n确认编号：{record['confirmation_id']}\n"
            f"有效期至：{record['expires_at']}\n"
            "本次取消尚未执行。你可以先提问，也可以说“确认取消”或“算了，不取消了”。"
        )
    if record.get("tool") == "cancel_refund":
        return (
            f"{record['summary']}\n确认编号：{record['confirmation_id']}\n"
            f"有效期至：{record['expires_at']}\n"
            "当前退款申请尚未撤回。你可以先提问，也可以说“确认撤回”或“算了，不撤了”。"
        )
    return (
        f"{record['summary']}\n"
        f"确认编号：{record['confirmation_id']}\n"
        f"有效期至：{record['expires_at']}\n"
        "当前尚未创建退款申请。"
        "你可以先提问，也可以说“确认提交”或“算了，不申请了”。"
    )


def format_confirmation_result(*, tool: str, result: dict) -> str:
    """把批准或拒绝的服务端结果转换为用户可读回复。"""
    is_cancel = tool == "cancel_order"
    is_withdraw = tool == "cancel_refund"

    if result.get("status") == "rejected":
        if is_cancel:
            return "已拒绝本次取消请求，本次未修改订单。"
        if is_withdraw:
            return "已拒绝本次撤回请求，退款申请保持原状态。"
        return "已拒绝当前操作，未创建退款申请。"

    if is_cancel and result.get("ok") and result.get("status") == "canceled":
        answer = f"订单 {result['order_id']} 已取消。"
        refund = result["refund"]
        if refund is None:
            return answer + "未付款订单无需退款，未生成退款流水。"
        amount = refund["amount_cents"]
        return (
            answer + f"\n模拟取消退款流水：{refund['refund_id']}\n"
            f"金额：{amount // 100}.{amount % 100:02d}元，流水状态：已完成。"
            "这是本地模拟结果，未发生真实资金划转。"
        )

    if is_withdraw and result.get("ok") and result.get("status") == "withdrawn":
        amount = result["amount_cents"]
        return (
            f"订单 {result['order_id']} 的退款申请 {result['refund_id']} 已撤回。\n"
            f"申请金额：{amount // 100}.{amount % 100:02d} 元\n"
            "订单状态未改变；如需退款，可以重新提交申请。"
        )

    if result.get("ok") and result.get("status") == "submitted":
        amount = result["amount_cents"]
        return (
            f"订单 {result['order_id']} 的退款申请已提交。\n"
            f"申请编号：{result['refund_id']}\n"
            f"申请金额：{amount // 100}.{amount % 100:02d} 元\n"
            "申请状态：待处理。提交申请不代表退款已到账。"
        )

    error = result.get("error", "INTERNAL_ERROR")
    if error == "CONFIRMATION_EXPIRED":
        if is_cancel:
            return "当前取消操作已过期，本次未修改订单。请重新发起取消。"
        if is_withdraw:
            return "当前撤回操作已过期，退款申请保持原状态。请重新发起撤回。"
        return "当前操作已过期，未创建退款申请。请重新发起申请。"
    if error == "CONFIRMATION_STALE":
        if is_cancel:
            return (
                "订单状态或付款信息已变化，本次未执行取消。"
                "请先拒绝当前操作，再重新发起取消以核对新摘要。"
            )
        if is_withdraw:
            return (
                "退款申请金额已变化，本次未执行撤回。"
                "请先拒绝当前操作，再重新发起撤回以核对新金额。"
            )
        return (
            "订单金额已变化，未提交退款申请。"
            "请先拒绝当前操作，再重新发起申请以核对新金额。"
        )
    if is_withdraw:
        if error == "REFUND_NOT_PENDING":
            return "该退款申请已进入处理或已结束，本次未撤回。请先查询退款进度。"
        if error == "NO_ACTIVE_REFUND":
            return "该订单当前没有可撤回的退款申请。"
        if error == "REFUND_NOT_FOUND":
            return "未找到可撤回的退款申请，本次未执行。"

    reason = result.get("reason", "当前操作无法执行。")
    if is_cancel:
        return f"本次未执行取消：{reason}"
    if is_withdraw:
        return f"本次未撤回退款申请：{reason}"
    return f"未创建新的退款申请：{reason}"


def _confirm_order_prompt(active: dict) -> str:
    order_id = active["order_id"]
    command = APPROVAL_COMMANDS[active["tool"]]
    return (
        f"本次未执行。待确认的操作仍属于订单 {order_id}。\n{active['summary']}\n"
        f"请核对后点击该订单的确认卡，或完整回复“{command} {order_id}”。"
    )


def _handle_pending_confirmation(
    active: dict,
    user_message: str,
    client,
    *,
    now: datetime | None,
    trace_id: str | None = None,
) -> str | None:
    """处理明确指令；返回 None 时，本轮继续只读问答。"""
    if active["status"] == "approved":
        return "当前线程有已批准且尚未结束的操作，请先处理该操作。"
    if active["tool"] not in APPROVAL_COMMANDS:
        return "无法识别当前待确认操作，本次未执行。"

    if mentions_other_order(user_message, active["order_id"]):
        note_order_switch(active)

    target = targeted_approval(user_message)
    if target is not None:
        if target != (APPROVAL_COMMANDS[active["tool"]], active["order_id"].upper()):
            return _confirm_order_prompt(active)
        expected_intent = "approve"
    else:
        expected_intent = confirmation_command(user_message, tool=active["tool"])
        if active["requires_order_id"] and (
            confirmation_command(user_message) == "approve" or user_message.strip() == "确认"
        ):
            return _confirm_order_prompt(active)
    if expected_intent is None:
        return None

    intent = classify_confirmation_intent(
        client,
        user_message=user_message,
        summary=active["summary"],
    )
    emit_trace(
        "confirmation.intent",
        run_id=trace_id,
        tool=active["tool"],
        intent=intent,
    )
    if intent != expected_intent:
        if active["requires_order_id"]:
            return _confirm_order_prompt(active)
        return (
            "尚未识别到明确的确认或拒绝决定，当前操作继续等待。\n"
            + _confirmation_answer(active)
        )

    # 确认编号和身份来自已读取的当前会话记录，不来自模型。
    context = {
        "user_id": active["user_id"],
        "session_id": active["session_id"],
        "thread_id": active["thread_id"],
        "confirmation_id": active["confirmation_id"],
    }

    # 模型识别可能耗时，实际执行时重新取时间。
    decision_time = now if now is not None else datetime.now(UTC)

    if intent == "reject":
        result = reject_confirmation(**context, now=decision_time)
    else:
        approve = {
            "cancel_order": approve_cancel_confirmation,
            "create_refund": approve_refund_confirmation,
            "cancel_refund": approve_withdraw_confirmation,
        }[active["tool"]]
        # 意图识别期间，另一个窗口可能已经切换订单。写事务内再次核对。
        result = approve(**context, now=decision_time, implicit_order=target is None)
        if result.get("error") == "CONFIRMATION_ORDER_REQUIRED":
            return _confirm_order_prompt(active)

    emit_trace(
        "confirmation.decision",
        run_id=trace_id,
        source="chat",
        tool=active["tool"],
        decision="reject" if intent == "reject" else "approve",
        status=result.get("status"),
        error=result.get("error"),
    )
    return format_confirmation_result(tool=active["tool"], result=result)


def _pending_cancel_eligibility(
    message: str, active: dict, state: ConversationState, *, now: datetime,
) -> str | None:
    """仅续答绑定于当前取消确认的资格问题。"""
    clarification = state.pending_clarification
    is_question = asks_cancel_eligibility(message)
    if not is_question and clarification is None:
        return None

    pending_id = clarification["pending_order_id"] if clarification else active["order_id"]
    queried_id = clarification["queried_order_id"] if clarification else state.last_queried_order_id
    reference = order_reference(message, choice_only=not is_question)
    if not is_question and reference not in {"pending", "queried", pending_id.upper(), queried_id.upper()}:
        # 新查询交给常规只读问答。含糊短答继续等待用户点明候选。
        if off_topic_reason(message) or any(word in message for word in (
            "查", "退款", "物流", "发货", "付款", "政策", "取消", "换个话题", "不问了",
        )):
            state.pending_clarification = None
            return None
        reference = None

    if reference is None and queried_id and queried_id != pending_id:
        state.pending_clarification = {
            "kind": "cancel_eligibility",
            "pending_order_id": pending_id,
            "queried_order_id": queried_id,
            "confirmation_id": active["confirmation_id"],
        }
        return f"你问哪笔订单能否取消？A 是正在等取消确认的 {pending_id}，B 是刚查过的 {queried_id}。"

    state.pending_clarification = None
    order_id = {"pending": pending_id, "queried": queried_id, None: pending_id}.get(reference, reference)
    if order_id is None:
        return "当前会话还没有最近查过的订单。请提供订单号。"
    if order_id == pending_id.upper():
        order_id = pending_id
    elif queried_id and order_id == queried_id.upper():
        order_id = queried_id
    result = check_cancel_eligibility(user_id=active["user_id"], order_id=order_id, now=now)
    if not result.get("ok"):
        return "未找到该订单。请核对订单号。"
    if order_id != active["order_id"]:
        note_order_switch(active)
    verdict = "可以取消" if result["eligible"] else "不能取消"
    return f"订单 {order_id} {verdict}。{result['reason']}"


def _pending_question_messages(
    messages: list, user_index: int, active: dict, last_queried_order_id: str | None,
) -> list:
    """仅为模型构造本轮的操作快照，原始聊天历史照常保存。"""
    model_messages = messages.copy()
    model_messages[user_index] = {
        "role": "user",
        "content": json.dumps(
            {
                "pending_action": {key: active[key] for key in ("order_id", "tool", "summary")},
                "last_queried_order_id": last_queried_order_id,
                "current_user_message": messages[user_index]["content"],
            },
            ensure_ascii=False,
        ),
    }
    return model_messages


def _token_event(text: str) -> dict:
    return {"event": "token", "data": {"text": text}}


def _emit_answer(messages: list, answer: str, *, stream: bool):
    """确定性回复统一收口：写入历史，流式时再输出完整文本。

    模型直接给出的文本回复不走这里——它的 assistant 消息已经写入历史，
    流式增量 token 也已经输出，重复输出会让 done.reply 变成两遍。
    """
    messages.append({"role": "assistant", "content": answer})
    if stream:
        yield _token_event(answer)


def _duration_budget_answer(budget: ExecutionBudget, trace_id: str, step: int) -> str:
    emit_trace("budget.exceeded", run_id=trace_id, step=step, kind="duration", **budget.snapshot())
    return TIME_BUDGET_ANSWER


def _automatic_tool(
    call_tool, name: str, args: dict, budget: ExecutionBudget, trace_id: str,
    *, messages: list | None = None, **context,
) -> dict:
    expired = budget.expired()
    if expired or not budget.has_tool_quota():
        error = "duration" if expired else "tool_calls"
        emit_trace("budget.exceeded", run_id=trace_id, kind=error, **budget.snapshot())
        answer = TIME_BUDGET_ANSWER if error == "duration" else TOOL_BUDGET_ANSWER
        code = "TIME_BUDGET_EXCEEDED" if expired else "BUDGET_EXCEEDED"
        return {"ok": False, "error": code, "answer": answer}
    budget.consume_tool()
    function = {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}
    call = SimpleNamespace(function=SimpleNamespace(**function))
    result = call_tool(call, **context)
    if messages is not None:
        call_id = f"call_{uuid4().hex}"
        messages.extend([
            {"role": "assistant", "tool_calls": [{"id": call_id, "type": "function", "function": function}]},
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False)},
        ])
    return result


def _logistics_answer(result: dict, order_id: str, state: ConversationState) -> str:
    failure = "本次未能确认物流信息，请稍后重试。"
    if result.get("ok") is not True:
        if result.get("error") == "ORDER_NOT_FOUND":
            return "未找到可查询的订单。"
        return failure
    if result.get("order_id") != order_id or "logistics" not in result:
        return failure

    state.last_queried_order_id = order_id
    logistics = result["logistics"]
    if logistics is None:
        return f"订单 {order_id} 暂无物流记录。"

    shipment = (
        f"订单 {order_id} 的模拟物流数据\n"
        f"承运商：{logistics['carrier']}\n运单号：{logistics['tracking_number']}"
    )
    if not logistics["events"]:
        return f"{shipment}\n暂无轨迹。"
    latest = logistics["events"][-1]
    return f"{shipment}\n最新轨迹：{latest['occurred_at']} {latest['description']}"


def _query_logistics(
    call_tool, order_id: str, budget: ExecutionBudget, trace_id: str,
    messages: list, state: ConversationState,
) -> str:
    result = _automatic_tool(
        call_tool, "get_logistics", {"order_id": order_id}, budget, trace_id, messages=messages,
    )
    return _logistics_answer(result, order_id, state)


def resume_logistics_checkpoint(
    checkpoint: dict, *, user_id: str, session_id: str, thread_id: str,
    messages: list, state: ConversationState,
) -> str:
    """恢复金额查询已选定的订单，并通过现有工具重新校验订单归属。"""
    trace_id = checkpoint["run_id"]
    order_id = checkpoint["order_id"]
    call_tool = partial(
        execute_tool, user_id=user_id, session_id=session_id, thread_id=thread_id, trace_id=trace_id,
    )
    budget = ExecutionBudget()
    budget.consume_tool()  # 金额查询已占用一个工具调用额度。
    messages.extend(checkpoint["messages"])
    answer = _query_logistics(call_tool, order_id, budget, trace_id, messages, state)
    messages.append({"role": "assistant", "content": answer})
    return answer


def _cancel_target(call_tool, lookup: dict, order_id: str, budget: ExecutionBudget, trace_id: str) -> str:
    result = _automatic_tool(
        call_tool, "cancel_order", {"order_id": order_id, "reason": lookup["cancel_reason"]},
        budget, trace_id, expected_cancel_amount=lookup["paid_amount_cents"],
    )
    if result.get("status") == "awaiting_confirmation":
        return _confirmation_answer(result)
    if result.get("error") == "POLICY_DENIED":
        next_step = (
            "你可以查询物流或退款资格。"
            if result["policy_code"] in {"STATUS_NOT_SUPPORTED", "ORDER_ALREADY_FULFILLED"} else
            "你可以查询订单状态或联系售后。"
        )
        return f"订单 {order_id} 无法取消。{result['reason']}{next_step}"
    if result.get("error") == "ORDER_AMOUNT_CHANGED":
        return f"订单 {order_id} 的实付金额已变化。请核对金额后重新发起取消。"
    if result.get("error") == "ORDER_NOT_FOUND":
        return "未找到该本人订单。请核对订单号，或重新按金额查找。"
    return result.get("answer") or _tool_failure_answer(result) or "未能准备取消。请先查询订单状态。"


def _cancel_lookup_reply(
    lookup: dict, call_tool, budget: ExecutionBudget, trace_id: str,
) -> tuple[str, dict | None]:
    if not lookup.get("ok"):
        answer = (
            lookup.get("answer") or _tool_failure_answer(lookup) or "暂时无法查找订单，请核对金额后重试。"
        )
        return answer, None
    orders = lookup["orders"]
    if lookup["offset"] == 0 and len(orders) == 1 and not lookup["has_more"]:
        return _cancel_target(call_tool, lookup, orders[0]["order_id"], budget, trace_id), None
    return _order_lookup_answer(lookup), lookup if orders else None


def _continue_cancel_selection(
    message: str, lookup: dict, call_tool, budget: ExecutionBudget, trace_id: str,
) -> tuple[str, dict | None]:
    choice = message.strip().rstrip("。！!.").strip()
    if choice in {"算了", "不取消了", "放弃", "放弃取消"}:
        return "已退出本次订单选择。", None
    if order_id := selected_order(choice, lookup["orders"]):
        return _cancel_target(call_tool, lookup, order_id, budget, trace_id), None
    if any(phrase in choice for phrase in ("取消政策", "取消规则", "取消订单的政策", "取消订单的规则")):
        result = _automatic_tool(call_tool, "get_policy", {"topic": "cancellation"}, budget, trace_id)
        if result.get("ok"):
            return f"{result['policy']}\n可以继续回复当前页的订单号或序号。", lookup
        return result.get("answer") or _tool_failure_answer(result) or "暂时无法查询取消政策。", lookup
    if choice == "看更多" and lookup["has_more"]:
        next_page = _automatic_tool(
            call_tool, "find_orders_by_amount", {
                "paid_amount_cents": lookup["paid_amount_cents"], "offset": lookup["next_offset"],
                "purpose": "cancel_order", "reason": lookup["cancel_reason"],
            }, budget, trace_id,
        )
        if next_page.get("ok") and next_page["orders"]:
            return _order_lookup_answer(next_page), next_page
        if next_page.get("ok"):
            return "没有更多候选。\n" + _order_lookup_answer(lookup), lookup
        answer = next_page.get("answer") or _tool_failure_answer(next_page) or "暂时无法查看下一页。"
        return answer, lookup
    return _order_lookup_answer(lookup), lookup


def _execute(
    user_message: str,
    user_id: str,
    messages: list,
    client,
    max_steps: int,
    *,
    session_id: str | None,
    thread_id: str | None,
    now: datetime | None,
    trace_id: str,
    budget: ExecutionBudget,
    state: ConversationState,
    stream: bool,
    save_checkpoint: Callable[[dict], None] | None = None,
) -> Generator[dict, None, str]:
    """唯一的执行内核；``stream`` 只决定输出通道，不改变任何执行规则。"""
    user_index = len(messages)
    turn_start_order_id = state.last_queried_order_id
    messages.append({"role": "user", "content": user_message})

    current_time = now if now is not None else datetime.now(UTC)
    has_context = all(
        isinstance(value, str) and value.strip()
        for value in (user_id, session_id, thread_id)
    )
    active = None
    if has_context:
        active = load_active_confirmation(
            user_id=user_id, session_id=session_id, thread_id=thread_id, now=current_time,
        )
    state.discard_finished_clarification(active)

    if active is not None:
        state.cancel_selection = None
        answer = _handle_pending_confirmation(active, user_message, client, now=now, trace_id=trace_id)
        if answer is None and active["tool"] == "cancel_order" and active["status"] == "pending":
            answer = _pending_cancel_eligibility(user_message, active, state, now=current_time)
        if answer is not None:
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

    pending_question = active is not None
    call_tool = partial(
        execute_tool, user_id=user_id, session_id=session_id, thread_id=thread_id,
        now=current_time, trace_id=trace_id, pending_question=pending_question,
    )
    if state.cancel_selection is not None:
        state.logistics_candidate_order_ids = None
        answer, state.cancel_selection = _continue_cancel_selection(
            user_message, state.cancel_selection, call_tool, budget, trace_id,
        )
        yield from _emit_answer(messages, answer, stream=stream)
        return answer

    if not pending_question and has_context and (
        confirmation_command(user_message) is not None or targeted_approval(user_message) is not None
    ):
        answer = "当前没有有效的待确认操作。请重新发起需要处理的操作。"
        yield from _emit_answer(messages, answer, stream=stream)
        return answer

    # 域外请求在这里终止，不进入模型循环，也不消耗工具配额。
    scope_reason = off_topic_reason(user_message)
    if scope_reason is not None:
        emit_trace(
            "scope.blocked",
            run_id=trace_id,
            reason=scope_reason,
            message_chars=len(user_message),
        )
        yield from _emit_answer(messages, SCOPE_REFUSAL, stream=stream)
        return SCOPE_REFUSAL

    if not pending_question and (order_id := logistics_query_order_id(user_message)):
        answer = _query_logistics(call_tool, order_id, budget, trace_id, messages, state)
        yield from _emit_answer(messages, answer, stream=stream)
        return answer

    if not pending_question:
        candidates = state.logistics_candidate_order_ids
        candidate_number = logistics_query_candidate_number(user_message, has_candidates=bool(candidates))
        if candidate_number is not None:
            if not candidates:
                answer = "当前没有可按序号查询的物流候选。请提供订单号，或重新按实付金额查找订单。"
            elif not 1 <= candidate_number <= len(candidates):
                answer = f"当前候选列表只有 {len(candidates)} 笔。请回复列表中的序号或订单号。"
            else:
                order_id = candidates[candidate_number - 1]
                answer = _query_logistics(call_tool, order_id, budget, trace_id, messages, state)
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

    previous_user_message = next((
        messages[index]["content"] for index in range(user_index - 1, -1, -1)
        if messages[index]["role"] == "user"
    ), "")
    intent = resolve_turn_intent(user_message, previous_user_message, pending_question=pending_question)
    action_order_id = None
    focus = None
    if active is not None and not active["requires_order_id"]:
        focus = resolve_order_focus(
            client, user_message, active["order_id"], timeout=budget.remaining_seconds(), trace_id=trace_id,
        )
        if focus != "same_order":
            note_order_switch(active)
            if focus == "switch_order":
                answer = (
                    f"订单 {active['order_id']} 的操作仍在等待确认，本次没有执行。"
                    "请提供你现在想查询的订单号。如要继续原操作，请核对原确认卡或写明原订单号。"
                )
                yield from _emit_answer(messages, answer, stream=stream)
                return answer
    elif intent == "read_only":
        intent, action_order_id = classify_action_request(
            client, user_message, timeout=budget.remaining_seconds(), trace_id=trace_id,
        )
    cancel_needs_lookup = intent == "cancel_by_amount"
    amount_cents = cancel_amount_cents(user_message) if cancel_needs_lookup else None
    if amount_cents is not None:
        lookup = _automatic_tool(
            call_tool, "find_orders_by_amount",
            {"paid_amount_cents": amount_cents, "purpose": "cancel_order"}, budget, trace_id,
        )
        answer, state.cancel_selection = _cancel_lookup_reply(lookup, call_tool, budget, trace_id)
        yield from _emit_answer(messages, answer, stream=stream)
        return answer

    logistics_order_id = None
    checkpoint_amount = logistics_query_amount_cents(user_message) if save_checkpoint else None
    looked_up_order = False
    cancel_loaded = False
    max_context_bytes = int(os.environ.get("AGENT_CONTEXT_MAX_BYTES", MAX_CONTEXT_BYTES))
    for step in range(max_steps + 1):
        summary_only = step == max_steps
        if budget.expired():
            answer = _duration_budget_answer(budget, trace_id, step)
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        tools = [] if summary_only else _turn_tools(intent, cancel_loaded=cancel_loaded)
        system_addendum = PENDING_QUESTION_PROMPT if pending_question else None
        if focus == "uncertain":
            system_addendum += "尚未确定用户所指的订单。需要具体订单时先追问订单号，不要默认使用待确认订单。"
        if intent == "read_only":
            system_addendum = READ_ONLY_PROMPT
        if summary_only:
            emit_trace("budget.exceeded", run_id=trace_id, step=step, kind="steps", **budget.snapshot())
            system_addendum = (
                f"{PENDING_QUESTION_PROMPT}\n\n{STEP_SUMMARY_PROMPT}"
                if pending_question else STEP_SUMMARY_PROMPT
            )

        model_messages = (
            _pending_question_messages(messages, user_index, active, turn_start_order_id)
            if active is not None else messages
        )
        try:
            window, context_stats = build_context(
                model_messages,
                tools,
                user_index=user_index,
                last_queried_order_id=None if pending_question else turn_start_order_id,
                system_addendum=system_addendum,
                max_bytes=max_context_bytes,
            )
        except ContextBudgetExceeded as exc:
            emit_trace(
                "context.budget_exceeded", run_id=trace_id, step=step,
                message_count=exc.message_count, request_bytes=exc.request_bytes, max_bytes=max_context_bytes,
            )
            yield from _emit_answer(messages, CONTEXT_BUDGET_ANSWER, stream=stream)
            return CONTEXT_BUDGET_ANSWER

        if context_stats["dropped"] or context_stats["truncated"]:
            emit_trace("context.trimmed", run_id=trace_id, step=step, **context_stats)
        allowed_tools = frozenset(tool["function"]["name"] for tool in tools)
        model_options = {}
        if summary_only:
            remaining_seconds = budget.remaining_seconds()
            if remaining_seconds <= 0:
                answer = _duration_budget_answer(budget, trace_id, step)
                yield from _emit_answer(messages, answer, stream=stream)
                return answer
            model_options["timeout"] = remaining_seconds
        emit_trace(
            "model.start", run_id=trace_id, step=step, message_count=len(window),
            request_bytes=context_stats["request_bytes"], available_tool_count=len(allowed_tools),
        )
        model_started = monotonic()
        model_status = "ok"
        message = None
        streamed_parts: list[str] = []
        buffer_tool_turns = pending_question or intent in {"cancel_by_id", "cancel_by_amount"} or summary_only
        try:
            if stream:
                for kind, value in stream_model(client, window, tools, **model_options):
                    if kind == "token":
                        streamed_parts.append(value)
                        if not buffer_tool_turns:
                            yield _token_event(value)
                    elif kind == "message":
                        message = value
            else:
                message = request_model(client, window, tools, **model_options)
        except GeneratorExit:
            model_status = "cancelled"
            raise
        except APIError:
            model_status = "error"
            if not summary_only:
                raise
        except Exception:
            model_status = "error"
            raise
        finally:
            emit_trace(
                "model.end",
                run_id=trace_id,
                step=step,
                status=model_status,
                duration_ms=round((monotonic() - model_started) * 1000, 2),
                tool_call_count=len(message.tool_calls or []) if message else 0,
                token_chars=sum(len(part) for part in streamed_parts),
            )

        if summary_only:
            if budget.expired():
                answer = _duration_budget_answer(budget, trace_id, step)
            elif message and message.content and message.content.strip() and not message.tool_calls:
                answer = message.content
            else:
                break
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        if stream and message is None:
            raise RuntimeError("流式模型没有返回完整消息")

        # 等待确认或处理取消时，仅显示没有工具调用的模型回复。
        if stream and (not buffer_tool_turns or not message.tool_calls):
            if buffer_tool_turns:
                for part in streamed_parts:
                    yield _token_event(part)
            # 兼容只返回完整消息、没有增量文本的模型替身。
            if message.content and not streamed_parts:
                yield _token_event(message.content)

        assistant_message = message.model_dump(exclude_none=True)
        if pending_question and message.tool_calls:
            assistant_message.pop("content", None)
        messages.append(assistant_message)

        if not message.tool_calls:
            answer = message.content or "模型没有返回文本。"
            if stream and not message.content and not streamed_parts:
                yield _token_event(answer)
            return answer

        awaiting = None
        logistics_lookup = None
        cancel_lookup = None
        tool_results = []
        budget_stop = None
        looking_up_order = not pending_question and any(
            call.function.name == "find_orders_by_amount" for call in message.tool_calls
        )
        looked_up_order = looked_up_order or looking_up_order
        for tool_call in message.tool_calls:
            if budget_stop is not None or budget.expired():
                # 超过截止时间后，剩余调用沿用首次触发的预算原因。
                budget_stop = budget_stop or "duration"
                error = "TIME_BUDGET_EXCEEDED" if budget_stop == "duration" else "BUDGET_EXCEEDED"
                result = {"ok": False, "error": error}
            elif awaiting is not None:
                # 给每个 tool_call 补齐结果，但不继续执行同一批的后续动作。
                result = {"ok": False, "error": "AWAITING_CONFIRMATION"}
            elif logistics_lookup is not None or cancel_lookup is not None:
                result = {"ok": False, "error": "ORDER_SELECTION_REQUIRED"}
            elif tool_call.function.name in allowed_tools and (
                (looking_up_order and tool_call.function.name == "get_logistics")
                or ((cancel_needs_lookup or looked_up_order) and tool_call.function.name == "cancel_order")
            ):
                result = {"ok": False, "error": "ORDER_LOOKUP_REQUIRED"}
            elif not budget.has_tool_quota():
                # 超预算也要补齐结果，否则消息序列不合法，下一轮直接 400。
                result = {"ok": False, "error": "BUDGET_EXCEEDED"}
                budget_stop = "tool_calls"
            else:
                budget.consume_tool()
                result = call_tool(
                    tool_call, logistics_order_id=logistics_order_id,
                    allowed_tools=allowed_tools, allow_cancel_lookup=cancel_needs_lookup,
                    action_order_id=action_order_id,
                )
                if result.get("ok"):
                    name = tool_call.function.name
                    if name == LOAD_TOOL:
                        # 当前批次继续使用 allowed_tools，新名单从下次模型调用生效。
                        cancel_loaded = True
                        emit_trace("tool.loaded", run_id=trace_id, step=step, tool=result["loaded_tool"])
                    elif name in {
                        "get_order", "get_logistics", "get_refund_status", "check_refund_eligibility",
                    }:
                        order = result.get("order", {}) if name == "get_order" else result
                        if order_id := order.get("order_id"):
                            state.last_queried_order_id = order_id
                            if active is not None and order_id != active["order_id"]:
                                note_order_switch(active)
                    elif name in {"list_orders", "list_refunds", "list_refund_eligibility"}:
                        state.logistics_candidate_order_ids = None
                if result.get("status") == "awaiting_confirmation":
                    awaiting = result
                if tool_call.function.name == "find_orders_by_amount" and result.get("ok"):
                    orders = result["orders"]
                    if "cancel_reason" in result:
                        cancel_lookup = result
                    elif result["offset"] == 0 and len(orders) == 1 and not result["has_more"]:
                        state.logistics_candidate_order_ids = None
                        logistics_order_id = orders[0]["order_id"]
                    else:
                        logistics_lookup = result
            tool_results.append(result)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

        if (
            save_checkpoint is not None and step == 0 and not pending_question
            and checkpoint_amount is not None and logistics_order_id is not None
            and len(tool_results) == 1 and tool_results[0]["paid_amount_cents"] == checkpoint_amount
        ):
            save_checkpoint({
                "run_id": trace_id,
                "order_id": logistics_order_id,
                "messages": messages[user_index:],
            })
            if stream:
                yield {"event": "checkpoint", "data": {"run_id": trace_id}}
            result = _automatic_tool(
                call_tool, "get_logistics", {"order_id": logistics_order_id}, budget, trace_id,
                messages=messages,
            )
            if stream and result.get("error") in {"TIME_BUDGET_EXCEEDED", "BUDGET_EXCEEDED"}:
                yield {
                    "event": "error",
                    "data": {
                        "error": "LOGISTICS_CONTINUATION_PAUSED",
                        "message": "订单已找到，请使用原运行编号继续查询物流。",
                    },
                }
                return result["answer"]
            answer = _logistics_answer(result, logistics_order_id, state)
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        if budget_stop is not None:
            answer = TIME_BUDGET_ANSWER if budget_stop == "duration" else TOOL_BUDGET_ANSWER
            if awaiting is not None:
                answer = f"{answer}\n{_confirmation_answer(awaiting)}"
            emit_trace(
                "budget.exceeded",
                run_id=trace_id,
                step=step,
                kind=budget_stop,
                **budget.snapshot(),
            )
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        if awaiting is not None:
            answer = _confirmation_answer(awaiting)
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        if cancel_lookup is not None:
            answer, state.cancel_selection = _cancel_lookup_reply(cancel_lookup, call_tool, budget, trace_id)
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        if logistics_lookup is not None:
            orders = logistics_lookup["orders"]
            if orders or logistics_lookup["offset"] == 0:
                state.logistics_candidate_order_ids = [order["order_id"] for order in orders] or None
            answer = _order_lookup_answer(logistics_lookup)
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        if pending_question and all(
            result.get("error") == PENDING_TOOL_NOT_ALLOWED for result in tool_results
        ):
            answer = "你可以继续查询订单或政策。要发起新的操作，请先确认或放弃当前操作。"
            yield from _emit_answer(messages, answer, stream=stream)
            return answer

        failure_answer = _single_tool_failure_answer(message.tool_calls, tool_results)
        if failure_answer is not None:
            yield from _emit_answer(messages, failure_answer, stream=stream)
            return failure_answer

    yield from _emit_answer(messages, STEP_BUDGET_ANSWER, stream=stream)
    return STEP_BUDGET_ANSWER


def run_agent(
    user_message: str,
    user_id: str,
    messages: list,
    client,
    max_steps: int = 4,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
    now: datetime | None = None,
    trace_id: str | None = None,
    budget: ExecutionBudget | None = None,
    state: ConversationState | None = None,
    save_checkpoint: Callable[[dict], None] | None = None,
) -> str:
    """非流式入口：驱动同一个内核，取回最终回复。"""
    if max_steps < 1:
        raise ValueError("max_steps 必须至少为 1")
    loop = _execute(
        user_message,
        user_id,
        messages,
        client,
        max_steps,
        session_id=session_id,
        thread_id=thread_id,
        now=now,
        trace_id=trace_id or new_run_id(),
        budget=budget or ExecutionBudget(),
        state=state if state is not None else ConversationState(),
        stream=False,
        save_checkpoint=save_checkpoint,
    )
    try:
        while True:
            # 非流式内核不产出对外事件；驱动它执行完并接收 return 值。
            next(loop)
    except StopIteration as finished:
        answer = finished.value
        if answer is None:
            raise RuntimeError("执行内核没有返回回复") from None
        return answer


def stream_agent(
    user_message: str,
    user_id: str,
    messages: list,
    client,
    max_steps: int = 4,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
    now: datetime | None = None,
    trace_id: str | None = None,
    budget: ExecutionBudget | None = None,
    state: ConversationState | None = None,
    save_checkpoint: Callable[[dict], None] | None = None,
):
    """流式入口：实时转发执行内核产出的事件。"""
    if max_steps < 1:
        raise ValueError("max_steps 必须至少为 1")
    yield from _execute(
        user_message,
        user_id,
        messages,
        client,
        max_steps,
        session_id=session_id,
        thread_id=thread_id,
        now=now,
        trace_id=trace_id or new_run_id(),
        budget=budget or ExecutionBudget(),
        state=state if state is not None else ConversationState(),
        stream=True,
        save_checkpoint=save_checkpoint,
    )
