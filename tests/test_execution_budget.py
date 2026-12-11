"""执行预算：工具调用配额、耗时上限、消息配对与流式行为。"""

import json
from datetime import UTC, datetime

import pytest
from openai.types.chat import ChatCompletionMessage

from app.harness.budget import (
    TIME_BUDGET_ANSWER,
    TOOL_BUDGET_ANSWER,
    ExecutionBudget,
)
from app.harness.confirmation import load_active_confirmation
from app.harness.runtime import create_messages, run_agent, stream_agent
from app.harness.tool_executor import execute_tool
from app.storage import database

NOW = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def order_database(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "retail.db")
    database.init_db()
    conn = database.get_connection()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO orders (order_id, user_id, status, paid_amount_cents)
                VALUES ('ORD-B1', 'USER-B', 'paid', 25900)
                """
            )
    finally:
        conn.close()


def multi_call(count: int) -> ChatCompletionMessage:
    return ChatCompletionMessage(
        role="assistant",
        content=None,
        tool_calls=[
            {
                "id": f"call_{index}",
                "type": "function",
                "function": {
                    "name": "get_order",
                    "arguments": json.dumps({"order_id": "ORD-B1"}),
                },
            }
            for index in range(count)
        ],
    )


def install_model(monkeypatch, message: ChatCompletionMessage) -> None:
    monkeypatch.setattr(
        "app.harness.runtime.request_model",
        lambda client, messages, tools, **kwargs: message,
    )


def test_budget_rejects_invalid_limits():
    with pytest.raises(ValueError):
        ExecutionBudget(max_tool_calls=0)
    with pytest.raises(ValueError):
        ExecutionBudget(max_seconds=0)


def test_tool_quota_stops_extra_calls(order_database, monkeypatch):
    install_model(monkeypatch, multi_call(10))
    messages = create_messages("测试")

    answer = run_agent(
        "查十个订单", "USER-B", messages, None, now=NOW,
        budget=ExecutionBudget(max_tool_calls=3),
    )

    assert answer == TOOL_BUDGET_ANSWER
    tool_messages = [m for m in messages if m["role"] == "tool"]
    assert len(tool_messages) == 10
    results = [json.loads(m["content"]) for m in tool_messages]
    assert sum(1 for r in results if r.get("error") == "BUDGET_EXCEEDED") == 7


def test_tool_quota_keeps_tool_call_pairing(order_database, monkeypatch):
    """超预算也必须给每个 tool_call 补结果，否则下一轮请求不合法。"""
    install_model(monkeypatch, multi_call(5))
    messages = create_messages("测试")

    run_agent(
        "查五个订单", "USER-B", messages, None, now=NOW,
        budget=ExecutionBudget(max_tool_calls=2),
    )

    assistant = next(m for m in messages if m.get("tool_calls"))
    declared = {call["id"] for call in assistant["tool_calls"]}
    answered = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
    assert declared == answered


def test_calls_within_budget_are_all_executed(order_database, monkeypatch):
    install_model(monkeypatch, multi_call(3))
    messages = create_messages("测试")

    answer = run_agent(
        "查三个订单", "USER-B", messages, None, max_steps=1, now=NOW,
        budget=ExecutionBudget(max_tool_calls=3),
    )

    assert "步数上限" in answer
    results = [
        json.loads(m["content"]) for m in messages if m["role"] == "tool"
    ]
    assert len(results) == 3
    assert all(r.get("error") != "BUDGET_EXCEEDED" for r in results)


def test_elapsed_budget_skips_model_call(order_database, monkeypatch):
    clock = FakeClock()
    budget = ExecutionBudget(max_seconds=5, clock=clock)
    clock.value = 6

    def fail_request_model(client, messages, tools):
        raise AssertionError("超时后不应再调用模型")

    monkeypatch.setattr(
        "app.harness.runtime.request_model", fail_request_model,
    )
    messages = create_messages("测试")

    answer = run_agent("你好", "USER-B", messages, None, now=NOW, budget=budget)

    assert answer == TIME_BUDGET_ANSWER
    assert messages[-1] == {"role": "assistant", "content": TIME_BUDGET_ANSWER}


def test_budget_exceeded_emits_trace(order_database, monkeypatch, tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRACE_ENABLED", "true")
    monkeypatch.setenv("TRACE_PATH", str(trace_path))
    install_model(monkeypatch, multi_call(4))

    run_agent(
        "查订单", "USER-B", create_messages("测试"), None, now=NOW,
        budget=ExecutionBudget(max_tool_calls=1),
    )

    events = [
        json.loads(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    exceeded = [e for e in events if e["event"] == "budget.exceeded"]
    assert exceeded
    assert exceeded[0]["kind"] == "tool_calls"
    assert exceeded[0]["tool_calls"] == 1
    assert exceeded[0]["max_tool_calls"] == 1


def test_stream_stops_at_tool_quota(order_database, monkeypatch):
    def fake_stream_model(client, messages, tools):
        yield "message", multi_call(4)

    monkeypatch.setattr("app.harness.runtime.stream_model", fake_stream_model)
    messages = create_messages("测试")

    events = list(
        stream_agent(
            "查订单", "USER-B", messages, None, now=NOW,
            budget=ExecutionBudget(max_tool_calls=1),
        )
    )

    assert events[-1]["data"]["text"] == TOOL_BUDGET_ANSWER
    results = [
        json.loads(m["content"]) for m in messages if m["role"] == "tool"
    ]
    assert sum(1 for r in results if r.get("error") == "BUDGET_EXCEEDED") == 3


def test_stream_elapsed_budget_skips_model_call(order_database, monkeypatch):
    clock = FakeClock()
    budget = ExecutionBudget(max_seconds=1, clock=clock)
    clock.value = 2

    def fail_stream_model(client, messages, tools):
        raise AssertionError("超时后不应再调用模型")
        yield  # pragma: no cover

    monkeypatch.setattr("app.harness.runtime.stream_model", fail_stream_model)

    events = list(
        stream_agent("你好", "USER-B", create_messages("测试"), None, now=NOW, budget=budget)
    )

    assert events == [{"event": "token", "data": {"text": TIME_BUDGET_ANSWER}}]


def test_stream_pauses_after_checkpoint_when_original_budget_expires(order_database, monkeypatch):
    clock = FakeClock()
    lookup = multi_call(1)
    lookup.tool_calls[0].function.name = "find_orders_by_amount"
    lookup.tool_calls[0].function.arguments = '{"paid_amount_cents":25900}'

    def stream_lookup(client, messages, tools):
        yield "message", lookup

    monkeypatch.setattr("app.harness.runtime.stream_model", stream_lookup)
    checkpoints = []
    budget = ExecutionBudget(max_seconds=1, clock=clock)
    events = stream_agent(
        "帮我查 259 元那笔订单的物流", "USER-B", create_messages("测试"), None, now=NOW,
        budget=budget, save_checkpoint=checkpoints.append,
    )
    assert next(events)["event"] == "checkpoint"
    assert checkpoints[0]["order_id"] == "ORD-B1"

    clock.value = 2
    (error,) = list(events)
    assert error["event"] == "error"
    assert error["data"]["error"] == "LOGISTICS_CONTINUATION_PAUSED"
    assert budget.tool_calls == 1


@pytest.mark.parametrize("stream", [False, True], ids=["sync", "stream"])
@pytest.mark.parametrize("scenario,dispatch_count", [
    ("late_model", 0),
    ("late_tool", 1),
    ("within_budget", 2),
])
def test_duration_deadline_applies_to_each_dispatch(
    order_database, monkeypatch, tmp_path, stream, scenario, dispatch_count,
):
    trace_path = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRACE_ENABLED", "true")
    monkeypatch.setenv("TRACE_PATH", str(trace_path))
    clock = FakeClock()
    budget = ExecutionBudget(clock=clock)
    model_replies = iter([multi_call(2), ChatCompletionMessage(role="assistant", content="查询完成。")])

    def fake_model(*args):
        if scenario == "late_model":
            clock.value = 31
        return next(model_replies)

    def fake_stream(*args):
        yield "message", fake_model(*args)

    executed = {}

    def record_tool(call, **kwargs):
        result = execute_tool(call, **kwargs)
        executed[call.id] = result
        if scenario == "late_tool":
            clock.value = 31
        return result

    monkeypatch.setattr("app.harness.runtime.request_model", fake_model)
    monkeypatch.setattr("app.harness.runtime.stream_model", fake_stream)
    monkeypatch.setattr("app.harness.runtime.execute_tool", record_tool)
    messages = create_messages("测试")
    args = ("查订单", "USER-B", messages, None)
    if stream:
        events = list(stream_agent(*args, now=NOW, budget=budget))
        answer = "".join(event["data"]["text"] for event in events if event["event"] == "token")
    else:
        answer = run_agent(*args, now=NOW, budget=budget)

    assert len(executed) == budget.tool_calls == dispatch_count
    assert messages[-1] == {"role": "assistant", "content": answer}
    declared = [call["id"] for call in messages[2]["tool_calls"]]
    tool_messages = [message for message in messages if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == declared
    assert all(result["ok"] for result in executed.values())
    skipped = {"ok": False, "error": "TIME_BUDGET_EXCEEDED"}
    assert [json.loads(message["content"]) for message in tool_messages] == [
        executed.get(call_id, skipped) for call_id in declared
    ]

    trace = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    exceeded = [event for event in trace if event["event"] == "budget.exceeded"]
    model_starts = [event for event in trace if event["event"] == "model.start"]
    if scenario == "within_budget":
        assert answer == "查询完成。"
        assert len(model_starts) == 2 and exceeded == []
    else:
        assert answer == TIME_BUDGET_ANSWER
        assert len(model_starts) == 1
        event, = exceeded
        assert event["kind"] == "duration" and event["tool_calls"] == dispatch_count


def test_duration_deadline_preserves_prepared_confirmation(order_database, monkeypatch):
    conn = database.get_connection()
    try:
        with conn:
            conn.execute(
                "UPDATE orders SET status = 'shipped', shipped_at = ? WHERE order_id = 'ORD-B1'",
                (NOW.isoformat(),),
            )
    finally:
        conn.close()

    response = multi_call(2).model_dump(exclude_none=True)
    response["tool_calls"][0]["function"] = {
        "name": "prepare_refund_confirmation",
        "arguments": json.dumps({"order_id": "ORD-B1", "reason": "商品少了一件"}, ensure_ascii=False),
    }
    install_model(monkeypatch, ChatCompletionMessage.model_validate(response))
    clock = FakeClock()
    budget = ExecutionBudget(clock=clock)

    def finish_after_deadline(call, **kwargs):
        result = execute_tool(call, **kwargs)
        clock.value = 31
        return result

    monkeypatch.setattr("app.harness.runtime.execute_tool", finish_after_deadline)
    messages = create_messages("测试")
    scope = {"user_id": "USER-B", "session_id": "sess_budget", "thread_id": "thread_budget", "now": NOW}
    answer = run_agent("帮我申请退款，商品少了一件", messages=messages, client=None, budget=budget, **scope)

    pending = load_active_confirmation(**scope)
    assert pending is not None and pending["status"] == "pending"
    assert TIME_BUDGET_ANSWER in answer and pending["confirmation_id"] in answer
    prepared, skipped = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    assert prepared["status"] == "awaiting_confirmation"
    assert prepared["confirmation_id"] == pending["confirmation_id"]
    assert skipped == {"ok": False, "error": "TIME_BUDGET_EXCEEDED"}
    assert budget.tool_calls == 1
