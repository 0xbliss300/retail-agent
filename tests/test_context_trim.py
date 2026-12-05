"""模型窗口预算、完整轮次和跨轮订单指代。"""

import json
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from openai.types.chat import ChatCompletionMessage

from app.harness.context import (
    MAX_CONTEXT_MESSAGES,
    TRIM_NOTICE,
    TRUNCATED_SUFFIX,
    build_context,
)
from app.harness.conversation import new_conversation, open_conversation, send_message, stream_message
from app.harness.runtime import CONTEXT_BUDGET_ANSWER, run_agent, stream_agent
from app.storage import database, seed

NOW = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)


def build_history(turns: int, *, tool_content: str = '{"ok": true}') -> list[dict]:
    """每轮 4 条：user → assistant(tool_calls) → tool → assistant(text)。"""
    messages = [{"role": "system", "content": "系统提示"}]
    for index in range(turns):
        call_id = f"call_{index}"
        messages.extend(
            [
                {"role": "user", "content": f"问题{index}"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "get_order", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call_id, "content": tool_content},
                {"role": "assistant", "content": f"回答{index}"},
            ]
        )
    return messages


def test_short_history_is_unchanged():
    messages = build_history(2)

    window, stats = build_context(messages, [], user_index=len(messages) - 4)

    assert window == messages
    assert stats["before"] == stats["after"] == 9
    assert stats["dropped"] == stats["dropped_turns"] == stats["truncated"] == 0


def test_long_history_is_trimmed_to_budget():
    messages = build_history(10)

    window, stats = build_context(messages, [], user_index=len(messages) - 4)

    assert stats["before"] == 41
    assert stats["dropped_turns"] == 5
    assert window[1:] == messages[21:]
    assert len(window) <= MAX_CONTEXT_MESSAGES
    assert stats["after"] == len(window)


def test_system_message_is_kept_and_notes_what_was_dropped():
    messages = build_history(10)

    window, stats = build_context(messages, [], user_index=len(messages) - 4)

    assert window[0]["role"] == "system"
    assert "系统提示" in window[0]["content"]
    assert TRIM_NOTICE.format(count=stats["dropped"]) in window[0]["content"]
    assert [m for m in window if m["role"] == "system"] == [window[0]]


def test_trimmed_window_has_no_orphan_tool_message():
    messages = build_history(10)

    for max_messages in range(6, 30):
        window, _ = build_context(messages, [], user_index=len(messages) - 4, max_messages=max_messages)
        assert window[0]["role"] == "system"
        assert window[1]["role"] == "user", max_messages

        declared = {
            call["id"]
            for message in window
            for call in (message.get("tool_calls") or [])
        }
        for message in window:
            if message["role"] == "tool":
                assert message["tool_call_id"] in declared


def test_recent_messages_are_preserved():
    messages = build_history(10)

    window, _ = build_context(messages, [], user_index=len(messages) - 4)

    assert window[-1] == messages[-1]
    assert window[-2] == messages[-2]


def test_long_tool_results_are_truncated():
    messages = build_history(3, tool_content="x" * 5000)

    window, stats = build_context(messages, [], user_index=len(messages) - 4, max_tool_chars=100)

    tools = [m for m in window if m["role"] == "tool"]
    assert tools
    assert all(len(m["content"]) == 100 + len(TRUNCATED_SUFFIX) for m in tools)
    assert all(m["content"].endswith(TRUNCATED_SUFFIX) for m in tools)
    assert stats["truncated"] == 3


def test_input_messages_are_not_modified():
    messages = build_history(10, tool_content="y" * 5000)
    snapshot = deepcopy(messages)

    build_context(messages, [], user_index=len(messages) - 4, max_messages=12, max_tool_chars=50)

    assert messages == snapshot


def test_byte_budget_includes_tool_definitions_and_multibyte_history():
    messages = build_history(2)
    messages[1]["content"] = "长" * 1000
    tools = [{"type": "function", "function": {"name": "get_order", "description": "查" * 1000}}]

    def payload_bytes(window, schemas):
        payload = json.dumps(
            {"messages": window, "tools": schemas}, ensure_ascii=False, separators=(",", ":"),
        )
        return len(payload.encode("utf-8"))

    budget = payload_bytes(messages, tools) - 1
    assert payload_bytes(messages, []) < budget

    window, stats = build_context(messages, tools, user_index=5, max_bytes=budget)

    assert window[1:] == messages[5:]
    assert stats["dropped_turns"] == 1
    assert stats["request_bytes"] == payload_bytes(window, tools) <= budget


@pytest.mark.parametrize("stream", [False, True])
def test_required_context_over_budget_returns_without_calling_model(monkeypatch, stream):
    def unexpected_model(*args):
        pytest.fail("必需上下文超预算时不应调用模型")

    monkeypatch.setenv("AGENT_CONTEXT_MAX_BYTES", "16384")
    monkeypatch.setattr("app.harness.runtime.request_model", unexpected_model)
    monkeypatch.setattr("app.harness.runtime.stream_model", unexpected_model)
    messages = [{"role": "system", "content": "系统提示"}]
    question = "退款政策" * 5000

    if stream:
        events = list(stream_agent(question, "USER-001", messages, None, now=NOW))
        assert events == [{"event": "token", "data": {"text": CONTEXT_BUDGET_ANSWER}}]
    else:
        assert run_agent(question, "USER-001", messages, None, now=NOW) == CONTEXT_BUDGET_ANSWER

    assert messages[1:] == [
        {"role": "user", "content": question},
        {"role": "assistant", "content": CONTEXT_BUDGET_ANSWER},
    ]


def test_restored_conversation_queries_logistics_after_order_turn_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "retail.db")
    monkeypatch.delenv("AGENT_CONTEXT_MAX_BYTES", raising=False)
    database.init_db()
    seed.seed_orders()
    seed.seed_logistics()
    order_id = "ORD-2002"
    first_question = f"帮我查 {order_id} 的订单详情"
    followup = "刚才查的那笔订单，快递到哪了？"
    order_snapshot = f'最近一次成功查询的订单号是 "{order_id}"'

    def tool_call(name):
        return ChatCompletionMessage(role="assistant", tool_calls=[{
            "id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps({"order_id": order_id})},
        }])

    def fake_request_model(client, messages, tools):
        question = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        last = messages[-1]
        if question == first_question:
            assert order_snapshot not in messages[0]["content"]
            if last["role"] == "user":
                return tool_call("get_order")
            assert json.loads(last["content"])["order"]["order_id"] == order_id
            return ChatCompletionMessage(role="assistant", content="订单已发货。")
        if question == followup:
            assert all(first_question != message.get("content") for message in messages)
            assert all(message.get("tool_call_id") != "call_get_order" for message in messages)
            assert len(messages) <= MAX_CONTEXT_MESSAGES
            assert order_snapshot in messages[0]["content"]
            if last["role"] == "user":
                return tool_call("get_logistics")
            assert last["tool_call_id"] == "call_get_logistics"
            result = json.loads(last["content"])
            assert result["order_id"] == order_id
            tracking_number = result["logistics"]["tracking_number"]
            return ChatCompletionMessage(role="assistant", content=f"运单号 {tracking_number}")
        return ChatCompletionMessage(role="assistant", content="请查看退款政策。")

    monkeypatch.setattr("app.harness.runtime.request_model", fake_request_model)
    context = new_conversation(user_id="USER-001")
    assert send_message(context=context, message=first_question, client=None, now=NOW)["history_saved"]
    for turn in range(12):
        result = send_message(context=context, message=f"请介绍退款政策第{turn}项", client=None, now=NOW)
        assert result["history_saved"]

    restored = open_conversation(
        user_id="USER-001", session_id=context["session_id"], thread_id=context["thread_id"], now=NOW,
    )
    assert restored["state"].last_queried_order_id == order_id
    result = send_message(context=restored, message=followup, client=None, now=NOW)

    assert result["history_saved"] and result["reply"] == "运单号 MOCK2002001"
    assert restored["messages"][1]["content"] == first_question
    assert restored["messages"][-4]["content"] == followup
    assert order_snapshot not in restored["messages"][0]["content"]


def test_restored_logistics_candidates_survive_context_trim(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "retail.db")
    monkeypatch.delenv("AGENT_CONTEXT_MAX_BYTES", raising=False)
    database.init_db()
    seed.seed_orders()
    seed.seed_logistics()
    with closing(database.get_connection()) as conn, conn:
        conn.execute("UPDATE orders SET paid_amount_cents = 8900 WHERE order_id = 'ORD-2001'")

    first_question = "帮我查 89 元那笔订单的物流"
    rerun_question = "再帮我查 1 元那笔订单的物流"
    followup = "查刚才列表第二笔的物流"
    lookup_id = "call_find_orders"
    policy_question = "退款政策是什么？"
    policy_id = "call_get_policy"
    saw_trimmed_window = False

    def tool_call(call_id, name, arguments):
        return ChatCompletionMessage(role="assistant", tool_calls=[{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }])

    def fake_request_model(client, messages, tools):
        nonlocal saw_trimmed_window
        question = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        if question == first_question:
            return tool_call(lookup_id, "find_orders_by_amount", {"paid_amount_cents": 8900})
        if question == rerun_question:
            return tool_call(lookup_id, "find_orders_by_amount", {"paid_amount_cents": 100})
        assert question == policy_question, "明确引用候选序号时不需要模型"
        if all("ORD-2002" not in (message.get("content") or "") for message in messages):
            assert all(message.get("tool_call_id") != lookup_id for message in messages)
            assert all(message.get("content") != first_question for message in messages)
            saw_trimmed_window = True
        if messages[-1]["role"] == "user":
            return tool_call(policy_id, "get_policy", {"topic": "refund"})
        return ChatCompletionMessage(role="assistant", content=json.loads(messages[-1]["content"])["policy"])

    monkeypatch.setattr("app.harness.runtime.request_model", fake_request_model)
    context = new_conversation(user_id="USER-001")
    first = send_message(context=context, message=first_question, client=None, now=NOW)
    assert first["history_saved"]
    assert "1. ORD-2001" in first["reply"] and "2. ORD-2002" in first["reply"]
    for _ in range(12):
        assert send_message(context=context, message=policy_question, client=None, now=NOW)["history_saved"]
    assert saw_trimmed_window

    restored = open_conversation(
        user_id="USER-001", session_id=context["session_id"], thread_id=context["thread_id"], now=NOW,
    )
    assert restored["state"].logistics_candidate_order_ids == ["ORD-2001", "ORD-2002"]
    assert restored["messages"][1]["content"] == first_question

    with closing(database.get_connection()) as conn, conn:
        conn.execute("""
            INSERT INTO logistics_events (event_id, order_id, user_id, occurred_at, description)
            VALUES ('new_event', 'ORD-2002', 'USER-001', '2026-11-03T09:00:00+00:00', '模拟：已送达')
        """)

    before_followup = len(restored["messages"])
    events = list(stream_message(context=restored, message=followup, client=None, now=NOW))
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["history_saved"]
    assert "MOCK2002001" in events[-1]["data"]["reply"]
    assert "模拟：已送达" in events[-1]["data"]["reply"]
    user, call, result, answer = restored["messages"][before_followup:]
    assert user["content"] == followup and answer["content"] == events[-1]["data"]["reply"]
    assert len(call["tool_calls"]) == 1
    function = call["tool_calls"][0]["function"]
    assert function["name"] == "get_logistics"
    assert json.loads(function["arguments"]) == {"order_id": "ORD-2002"}
    assert json.loads(result["content"])["order_id"] == "ORD-2002"

    for chat, question, expected in [
        (restored, "查刚才列表第三笔的物流", "只有 2 笔"),
        (new_conversation(user_id="USER-001"), followup, "没有可按序号查询的物流候选"),
    ]:
        previous_count = len(chat["messages"])
        result = send_message(context=chat, message=question, client=None, now=NOW)
        assert expected in result["reply"]
        assert [message["role"] for message in chat["messages"][previous_count:]] == ["user", "assistant"]

    assert send_message(context=restored, message=rerun_question, client=None, now=NOW)["history_saved"]
    assert restored["state"].logistics_candidate_order_ids is None
