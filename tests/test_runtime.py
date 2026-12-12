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
from app.harness.recovery import READ_ONLY_TOOLS
from app.harness.runtime import ConversationState, create_messages, run_agent, stream_agent
from app.harness.tool_executor import execute_tool
from app.harness.tool_permissions import resolve_turn_intent
from app.storage import database, seed


def reply(content=None, arguments=None, name="get_order", call_id="call_test"):
    calls = None
    if arguments is not None:
        calls = [{"id": call_id, "type": "function", "function": {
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
        assert {"prepare_refund_confirmation", "withdraw_refund"}.isdisjoint(tool_names)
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


@pytest.fixture
def refund_demo(cancellation_demo):
    seed.seed_extra_orders()  # ORD-4002 可申请
    seed.seed_orders()
    seed.seed_refunds()  # ORD-2001 有待处理申请，可以撤回
    return {key: cancellation_demo[key] for key in ("user_id", "session_id", "thread_id")}


@pytest.mark.parametrize(("name", "arguments", "question"), [
    ("cancel_order", '{"order_id":"ORD-3001","reason":"不需要了"}', "查一下这笔订单"),
    ("load_tool", '{"name":"cancel_order"}', "怎么取消订单"),
    ("find_orders_by_amount", '{"paid_amount_cents":8900,"purpose":"cancel_order"}',
     "如果帮我取消 89 元的订单，会退款吗？"),
    ("prepare_refund_confirmation", '{"order_id":"ORD-4002","reason":"商品破损"}', "查一下 ORD-4002 的退款进度"),
    ("withdraw_refund", '{"order_id":"ORD-2001"}', "查一下 ORD-2001 的退款进度"),
])
def test_query_rejects_forged_operation(refund_demo, monkeypatch, tmp_path, name, arguments, question):
    messages = create_messages(SYSTEM_PROMPT)
    messages.extend([{"role": "user", "content": "帮我申请退款"}, {"role": "assistant", "content": "请提供订单号。"}])
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRACE_ENABLED", "true")
    monkeypatch.setenv("TRACE_PATH", str(trace))
    state = ConversationState()

    def model(client, window, tools):
        schemas = {t["function"]["name"]: t["function"] for t in tools}
        assert schemas.keys() == READ_ONLY_TOOLS
        lookup = schemas["find_orders_by_amount"]
        assert set(lookup["parameters"]["properties"]) == {"paid_amount_cents", "offset"}
        assert "取消" not in lookup["description"]
        if window[-1]["role"] == "user":
            return reply(name=name, arguments=arguments, call_id="call_forbidden")
        result = json.loads(window[-1]["content"])
        if result.get("error"):
            assert result["error"] == "TOOL_NOT_ALLOWED"
            assert window[-1]["tool_call_id"] == "call_forbidden"
            return reply(name="get_refund_status", arguments='{"order_id":"ORD-2001"}', call_id="call_status")
        assert window[-1]["tool_call_id"] == "call_status" and result["ok"]
        return reply("退款申请待处理。")

    scope = dict(messages=messages, client=None, state=state, **refund_demo)
    with closing(database.get_connection()) as conn:
        initial = list(conn.iterdump())
        if name == "withdraw_refund":
            monkeypatch.setattr("app.harness.runtime.stream_model", lambda *args: [("message", model(*args))])
            events = list(stream_agent(question, **scope))
            assert [e["data"]["text"] for e in events if e["event"] == "token"] == ["退款申请待处理。"]
        else:
            monkeypatch.setattr("app.harness.runtime.request_model", model)
            assert run_agent(question, **scope) == "退款申请待处理。"
        assert state.cancel_selection is None
        assert list(conn.iterdump()) == initial
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    calls = [event for event in events if event["event"] == "tool.call"]
    assert [(e["tool"], e["attempts"]) for e in calls] == [(name, 0), ("get_refund_status", 1)]


@pytest.mark.parametrize(("message", "allowed", "confirmation"), [
    ("请帮我申请 ORD-4002 的退款，商品破损", "prepare_refund_confirmation", "create_refund"),
    ("帮我撤回 ORD-2001 的退款申请", "withdraw_refund", "cancel_refund"),
])
def test_refund_turn_prepares_only_requested_operation(refund_demo, monkeypatch, message, allowed, confirmation):
    messages = create_messages(SYSTEM_PROMPT)
    calls = {
        "prepare_refund_confirmation": '{"order_id":"ORD-4002","reason":"商品破损"}',
        "withdraw_refund": '{"order_id":"ORD-2001"}',
    }

    def model(client, window, tools):
        assert {t["function"]["name"] for t in tools} == READ_ONLY_TOOLS | {allowed}
        if window[-1]["role"] == "user":
            other = next(name for name in calls if name != allowed)
            return reply(name=other, arguments=calls[other])
        assert json.loads(window[-1]["content"])["error"] == "TOOL_NOT_ALLOWED"
        return reply(name=allowed, arguments=calls[allowed])

    monkeypatch.setattr("app.harness.runtime.request_model", model)
    with closing(database.get_connection()) as conn:
        before = list(conn.iterdump())
        assert "确认编号" in run_agent(message, messages=messages, client=None, **refund_demo)
        rows = conn.execute("SELECT tool, status FROM confirmations").fetchall()
        assert [tuple(row) for row in rows] == [(confirmation, "pending")]
        assert [row for row in conn.iterdump() if not row.startswith('INSERT INTO "confirmations"')] == before


@pytest.mark.parametrize(("previous", "message", "expected"), [
    ("", "帮我申请退款，原因是颜色不对", "refund_apply"),
    ("帮我取消订单，原因是地址填错了", "ORD-3001", "cancel_by_id"),
    ("帮我申请 ORD-4002 的退款", "商品破损", "refund_apply"),
    ("撤回退款申请", "ORD-2001", "refund_withdraw"),
    ("帮我取消 ORD-3001", "它发货了吗", "read_only"),
    ("帮我取消 ORD-3001，不需要了", "买错了", "read_only"),
    ("帮我申请 ORD-4002 的退款", "不需要了", "read_only"),
    ("帮我撤回 ORD-2001 的退款申请", "商品破损", "read_only"),
    ("查下退款状态", "原因是商品破损", "read_only"),
    ("", "先别撤回退款申请", "read_only"),
    ("", "客服说“帮我取消 ORD-3001”", "read_only"),
    ("", "取消 89 元的订单，然后帮我申请退款", "read_only"),
    ("", "先查一下，能退就帮我退", "read_only"),
])
def test_permission_requires_single_action_or_missing_detail(previous, message, expected):
    assert resolve_turn_intent(message, previous, pending_question=False) == expected


@pytest.mark.parametrize(("order_id", "prepare", "command", "expected"), [
    ("ORD-4002", "prepare_refund_confirmation", "确认提交", "pending"),
    ("ORD-2001", "withdraw_refund", "确认撤回", "withdrawn"),
    ("ORD-3001", "cancel_order", "确认取消", "canceled"),
])
def test_cross_order_approval_requires_original_target(
    refund_demo, monkeypatch, order_id, prepare, command, expected,
):
    # 每轮重建运行时，模拟只找回确认记录、聊天历史不可用的情况。
    def send(text):
        return run_agent(text, messages=create_messages(SYSTEM_PROMPT), client=None, **refund_demo)

    requests = {
        "prepare_refund_confirmation": "帮我申请 ORD-4002 的退款，商品破损",
        "withdraw_refund": "帮我撤回 ORD-2001 的退款申请",
        "cancel_order": "帮我取消 ORD-3001，买错了",
    }
    args = {"order_id": order_id}
    responses = []
    if prepare == "cancel_order":
        responses.append(reply(name="load_tool", arguments='{"name":"cancel_order"}'))
    if prepare != "withdraw_refund":
        args["reason"] = "买错了" if prepare == "cancel_order" else "商品破损"
    responses.extend([
        reply(name=prepare, arguments=json.dumps(args)),
        reply(name="get_order", arguments='{"order_id":"ORD-2002"}'),
        reply("ORD-2002 已发货。"),
    ])
    monkeypatch.setattr("app.harness.runtime.request_model", lambda *args: responses.pop(0))
    monkeypatch.setattr("app.harness.runtime.classify_confirmation_intent", lambda *a, **kw: pytest.fail())
    assert "确认编号" in send(requests[prepare])
    assert "已发货" in send("查一下刚才那笔的状态")
    with closing(database.get_connection()) as conn:
        before = list(conn.iterdump())
        wrong_action = "确认撤回" if prepare == "cancel_order" else "确认取消"
        for text in (command, f"{command} ORD-2002", f"{wrong_action} {order_id}"):
            assert f"{command} {order_id}" in send(text)
        assert list(conn.iterdump()) == before
        assert conn.execute("SELECT status FROM confirmations").fetchone()[0] == "pending"

        monkeypatch.setattr("app.harness.runtime.classify_confirmation_intent", lambda *a, **kw: "approve")
        assert order_id in send(f"{command} {order_id}")
        assert conn.execute("SELECT status FROM confirmations").fetchone()[0] == "consumed"
        table = "orders" if prepare == "cancel_order" else "refund_requests"
        row = conn.execute(f"SELECT status FROM {table} WHERE order_id=?", (order_id,)).fetchone()
        assert row["status"] == expected
        assert conn.execute("SELECT status FROM orders WHERE order_id='ORD-2002'").fetchone()[0] == "shipped"
        assert conn.execute("SELECT COUNT(*) FROM refund_requests WHERE order_id='ORD-2002'").fetchone()[0] == 0


@pytest.mark.parametrize("switch", ["换到 ORD-2002", "换一笔订单", "换一笔看看", "看另一笔", "换到第二笔"])
def test_other_window_switches_order_during_approval(refund_demo, monkeypatch, switch):
    def send(text):
        return run_agent(text, messages=create_messages(SYSTEM_PROMPT), client=None, **refund_demo)

    responses = iter([
        reply(name="prepare_refund_confirmation", arguments='{"order_id":"ORD-4002","reason":"商品破损"}'),
        reply("请说明想查什么。"),
    ])
    monkeypatch.setattr("app.harness.runtime.request_model", lambda *args: next(responses))
    assert "确认编号" in send("帮我申请 ORD-4002 的退款，商品破损")

    def switch_order(*args, **kwargs):
        send(switch)
        return "approve"

    monkeypatch.setattr("app.harness.runtime.classify_confirmation_intent", switch_order)
    assert "确认提交 ORD-4002" in send("确认提交")
    # 重新进入会话后，缺少订单号的批准也必须在调用分类模型前被拦截。
    monkeypatch.setattr("app.harness.runtime.classify_confirmation_intent", lambda *a, **kw: pytest.fail())
    assert "确认提交 ORD-4002" in send("确认提交")
    with closing(database.get_connection()) as conn:
        assert conn.execute("SELECT status FROM confirmations").fetchone()[0] == "pending"
        assert conn.execute("SELECT COUNT(*) FROM refund_requests WHERE order_id='ORD-4002'").fetchone()[0] == 0


@pytest.mark.parametrize(("reported", "evidence", "expected"), [
    ("refund_apply", "不存在的原话", "TOOL_NOT_ALLOWED"),
    ("refund_withdraw", "把钱退回来", "TOOL_NOT_ALLOWED"),
    ("refund_apply", "把钱退回来", "ACTION_ORDER_MISMATCH"),
])
def test_semantic_action_cannot_expand_permissions(refund_demo, monkeypatch, reported, evidence, expected):
    def classify(client, messages, tools, *, timeout):
        assert [t["function"]["name"] for t in tools] == ["report_turn_intent"]
        assert 0 < timeout <= 12
        args = {"intent": reported, "evidence": evidence}
        return reply(name="report_turn_intent", arguments=json.dumps(args))

    def model(client, window, tools):
        if window[-1]["role"] == "tool":
            return reply("未办理。")
        return reply(name="prepare_refund_confirmation", arguments='{"order_id":"ORD-4002","reason":"破损"}')

    monkeypatch.setattr("app.agent.turn_intent.request_model", classify)
    monkeypatch.setattr("app.harness.runtime.request_model", model)
    messages = create_messages(SYSTEM_PROMPT)
    run_agent("ORD-2002 拉链坏了，麻烦替我把钱退回来", messages=messages, client=object(), **refund_demo)
    assert json.loads(messages[-2]["content"])["error"] == expected
    with closing(database.get_connection()) as db:
        assert db.execute("SELECT COUNT(*) FROM confirmations").fetchone()[0] == 0


@pytest.mark.parametrize("report", ["switch_order", "same_order", "timeout"])
def test_ambiguous_reference_protects_pending_order(refund_demo, monkeypatch, report):
    def classify(*args, **kwargs):
        if report == "timeout":
            raise TimeoutError
        return reply(name="report_turn_intent", arguments=json.dumps({"intent": report, "evidence": "昨天"}))

    def model(client, window, tools):
        if window[-1]["content"].startswith("帮我申请"):
            return reply(
                name="prepare_refund_confirmation", arguments='{"order_id":"ORD-4002","reason":"破损"}',
            )
        return reply("请提供订单号。")

    monkeypatch.setattr("app.agent.turn_intent.request_model", classify)
    monkeypatch.setattr("app.harness.runtime.request_model", model)
    monkeypatch.setattr("app.harness.runtime.classify_confirmation_intent", lambda *a, **kw: pytest.fail())
    messages = create_messages(SYSTEM_PROMPT)
    for text in ("帮我申请 ORD-4002 的退款，商品破损", "我说的是昨天买的那个", "确认提交"):
        answer = run_agent(text, messages=messages, client=object(), **refund_demo)
    assert "确认提交 ORD-4002" in answer
    with closing(database.get_connection()) as db:
        assert tuple(db.execute("SELECT status, requires_order_id FROM confirmations").fetchone()) == (
            "pending", 1,
        )
        assert db.execute("SELECT COUNT(*) FROM refund_requests WHERE order_id='ORD-4002'").fetchone()[0] == 0


if __name__ == "__main__":
    unittest.main()
