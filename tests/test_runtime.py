"""离线验证运行时：模拟模型，使用独立的临时业务数据库。"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from openai.types.chat import ChatCompletionMessage

from app.agent.prompts import SYSTEM_PROMPT
from app.agent.scope import SCOPE_REFUSAL, off_topic_reason
from app.harness.conversation import new_conversation, send_message
from app.harness.runtime import create_messages, run_agent, stream_agent
from app.harness.tool_executor import execute_tool
from app.storage import database, seed


def reply(content=None, arguments=None, name="get_order"):
    calls = None
    if arguments is not None:
        calls = [{"id": "call_test", "type": "function", "function": {
            "name": name, "arguments": arguments,
        }}]
    return ChatCompletionMessage(role="assistant", content=content, tool_calls=calls)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        db_path = Path(self.temp_dir.name) / "retail.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE orders (order_id TEXT PRIMARY KEY, user_id TEXT, "
                         "status TEXT, paid_amount_cents INTEGER, "
                         "paid_at TEXT, shipped_at TEXT, delivered_at TEXT)")
            conn.execute("INSERT INTO orders (order_id, user_id, status, paid_amount_cents) "
                         "VALUES (?, ?, ?, ?)",
                         ("ORD-1001", "USER-001", "paid", 9900))
            conn.commit()
        finally:
            conn.close()
        patcher = patch("app.storage.database.DB_PATH", db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_clarification_then_query_keeps_history(self):
        messages = create_messages(SYSTEM_PROMPT)
        responses = [reply("请提供订单号"), reply(arguments='{"order_id":"ORD-1001"}'),
                     reply("订单已支付，实付99元")]
        with patch("app.harness.runtime.request_model", side_effect=responses) as model:
            self.assertEqual(run_agent("帮我查订单", "USER-001", messages, None), "请提供订单号")
            self.assertEqual(run_agent("ORD-1001", "USER-001", messages, None), "订单已支付，实付99元")
        self.assertEqual(model.call_count, 3)
        self.assertEqual([m["role"] for m in messages],
                         ["system", "user", "assistant", "user", "assistant", "tool", "assistant"])
        result = json.loads(messages[-2]["content"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["order"]["paid_amount_cents"], 9900)
        self.assertEqual(messages[-2]["tool_call_id"], "call_test")

    def test_other_user_cannot_read_order(self):
        call = reply(arguments='{"order_id":"ORD-1001"}').tool_calls[0]
        self.assertEqual(execute_tool(call, "USER-002"),
                         {"ok": False, "error": "ORDER_NOT_FOUND"})

    def test_invalid_calls_are_rejected(self):
        cases = [("get_order", "not json", "INVALID_ARGUMENTS"),
                 ("get_order", '{"order_id":"ORD-1001","user_id":"USER-001"}', "INVALID_ARGUMENTS"),
                 ("get_order", '{"order_id":42}', "INVALID_ARGUMENTS"),
                 ("delete_order", '{}', "UNKNOWN_TOOL")]
        for name, arguments, error in cases:
            with self.subTest(name=name, arguments=arguments):
                call = reply(arguments=arguments, name=name).tool_calls[0]
                self.assertEqual(execute_tool(call, "USER-001")["error"], error)

    def test_budget_stops_loop_and_sessions_are_separate(self):
        messages = create_messages(SYSTEM_PROMPT)
        with patch("app.harness.runtime.request_model",
                   return_value=reply(arguments='{"order_id":"ORD-1001"}')) as model:
            answer = run_agent("查订单", "USER-001", messages, None, max_steps=2)
        self.assertEqual(model.call_count, 3)
        assert model.call_args.args[2] == []
        self.assertEqual(sum(m["role"] == "tool" for m in messages), 2)
        self.assertIn("步数上限", answer)
        self.assertEqual(messages[-1], {"role": "assistant", "content": answer})
        self.assertEqual(len(create_messages(SYSTEM_PROMPT)), 1)

    def test_off_topic_request_skips_model_entirely(self):
        """域外请求在运行时终止：0 次模型调用，历史只多一条确定性拒答。"""
        messages = create_messages(SYSTEM_PROMPT)
        with patch("app.harness.runtime.request_model") as model:
            answer = run_agent("用 Python 写一个冒泡排序", "USER-001", messages, None)
        self.assertEqual(model.call_count, 0)
        self.assertEqual(answer, SCOPE_REFUSAL)
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant"])

    def test_in_domain_messages_are_not_blocked(self):
        """闸门必须放行真实售后请求，否则省下的 token 换成了误拒。"""
        for text in ("帮我查订单", "ORD-1001 是什么", "继续", "你好", "能不能退款"):
            with self.subTest(text=text):
                self.assertIsNone(off_topic_reason(text))

    def test_sync_and_stream_share_one_execution_path(self):
        """同一场景两条入口必须给出相同回复与消息历史，防止规则只加到一条路径。"""
        system_prompt = SYSTEM_PROMPT
        text_reply = reply("你好")
        cases = [
            (
                "模型文本回复",
                "你好",
                [text_reply],
                [("token", "你"), ("token", "好"), ("message", text_reply)],
            ),
            ("域外闸门", "用 Python 写一个冒泡排序", [], []),
        ]

        for label, message, responses, chunks in cases:
            with self.subTest(label=label):
                sync_messages = create_messages(system_prompt)
                stream_messages = create_messages(system_prompt)

                with patch("app.harness.runtime.request_model", side_effect=list(responses)):
                    sync_answer = run_agent(message, "USER-001", sync_messages, None)
                with patch(
                    "app.harness.runtime.stream_model",
                    side_effect=lambda *args, _chunks=chunks, **kwargs: iter(_chunks),
                ):
                    events = list(
                        stream_agent(message, "USER-001", stream_messages, None)
                    )
                stream_answer = "".join(
                    event["data"]["text"]
                    for event in events
                    if event["event"] == "token"
                )

                self.assertEqual(stream_answer, sync_answer)
                self.assertEqual(stream_messages, sync_messages)


@pytest.fixture
def cancellation_demo(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "retail.db")
    database.init_db()
    seed.seed_cancellation_orders()
    return new_conversation(user_id="USER-001")


def test_model_loads_cancel_then_prepares_confirmation(cancellation_demo, monkeypatch, tmp_path):
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRACE_ENABLED", "true")
    monkeypatch.setenv("TRACE_PATH", str(trace))
    load = reply(name="load_tool", arguments='{"name":"cancel_order"}')
    cancel = reply(name="cancel_order", arguments='{"order_id":"ORD-3001","reason":"不需要了"}')
    early_cancel = cancel.tool_calls[0].model_copy(update={"id": "call_early_cancel"})
    batch = load.model_copy(update={"tool_calls": [load.tool_calls[0], early_cancel]})
    tool_lists = []

    def model(client, messages, tools):
        tool_names = {tool["function"]["name"] for tool in tools}
        tool_lists.append(tool_names)
        if len(tool_lists) == 1:
            assert "load_tool" in tool_names and "cancel_order" not in tool_names
            return batch
        assert "cancel_order" in tool_names and "load_tool" not in tool_names
        assert json.loads(messages[-2]["content"])["loaded_tool"] == "cancel_order"
        assert json.loads(messages[-1]["content"])["error"] == "TOOL_NOT_ALLOWED"
        with closing(database.get_connection()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM confirmations").fetchone()[0] == 0
        return cancel

    monkeypatch.setattr("app.harness.runtime.request_model", model)
    response = send_message(context=cancellation_demo, message="帮我取消 ORD-3001，不需要了", client=None)

    assert len(tool_lists) == 2
    assert response["pending_action"]["order_id"] == "ORD-3001"
    assert response["pending_action"]["status"] == "pending"
    with closing(database.get_connection()) as conn:
        assert conn.execute("SELECT status FROM orders WHERE order_id='ORD-3001'").fetchone()[0] == "unpaid"
        assert conn.execute("SELECT COUNT(*) FROM confirmations").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM operation_logs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM refund_requests").fetchone()[0] == 0
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert [event["available_tool_count"] for event in events if event["event"] == "model.start"] == [
        len(tools) for tools in tool_lists
    ]
    assert [event["step"] for event in events if event["event"] == "tool.loaded"] == [0]


def test_cancel_tool_must_be_loaded_again_after_user_supplies_reason(cancellation_demo, monkeypatch):
    load = reply(name="load_tool", arguments='{"name":"cancel_order"}')
    cancel = reply(name="cancel_order", arguments='{"order_id":"ORD-3001","reason":"不需要了"}')
    script = iter([
        ("load_tool", load), ("cancel_order", reply("请提供取消原因。")),
        ("load_tool", load), ("cancel_order", cancel),
    ])

    def model(client, messages, tools):
        expected, response = next(script)
        names = {tool["function"]["name"] for tool in tools}
        assert names.intersection({"load_tool", "cancel_order"}) == {expected}
        return response

    monkeypatch.setattr("app.harness.runtime.request_model", model)
    first = send_message(context=cancellation_demo, message="帮我取消 ORD-3001", client=None)
    assert first["pending_action"] is None
    assert first["reply"] == "请提供取消原因。"
    second = send_message(context=cancellation_demo, message="不需要了", client=None)
    assert second["pending_action"]["status"] == "pending"


@pytest.mark.parametrize(("name", "arguments"), [
    ("cancel_order", '{"order_id":"ORD-3001","reason":"不需要了"}'),
    ("load_tool", '{"name":"cancel_order"}'),
    ("find_orders_by_amount", '{"paid_amount_cents":0,"purpose":"cancel_order"}'),
])
def test_query_rejects_forged_cancellation(cancellation_demo, monkeypatch, name, arguments):
    messages = cancellation_demo["messages"]

    def model(client, window, tools):
        assert {"load_tool", "cancel_order"}.isdisjoint(tool["function"]["name"] for tool in tools)
        if window[-1]["role"] == "user":
            return reply(name=name, arguments=arguments)
        assert json.loads(window[-1]["content"]) == {"ok": False, "error": "TOOL_NOT_ALLOWED"}
        return reply("请提供要查询的订单号。")

    monkeypatch.setattr("app.harness.runtime.request_model", model)
    scope = {key: cancellation_demo[key] for key in ("user_id", "session_id", "thread_id")}
    with closing(database.get_connection()) as conn:
        initial = list(conn.iterdump())
        answer = run_agent("查一下这笔订单", messages=messages, client=None, **scope)
        assert answer == "请提供要查询的订单号。"
        assert list(conn.iterdump()) == initial


if __name__ == "__main__":
    unittest.main()
