"""默认使用离线客户端。显式启用后可单独运行真实模型验收。"""

import json
import os
import sys
from contextlib import closing

import pytest
from openai.types.chat import ChatCompletionMessage

from app.agent.model_client import create_client
from app.harness.conversation import new_conversation, send_message
from app.storage import database, seed
from eval import run_eval
from eval.fixtures import FIXED_NOW, isolated_database, seed_order
from eval.harness import ScriptedClient
from eval.llm_case_schema import load_llm_case
from eval.llm_harness import run_llm_case
from eval.metrics import build_multi_case_summary, build_run_summary
from eval.oracle import count_write_rows


@pytest.mark.network
@pytest.mark.skipif(os.getenv("RUN_LIVE_INTENT") != "1", reason="仅显式启用时使用真实模型")
def test_live_hybrid_intent(tmp_path, monkeypatch):
    """使用真实模型、临时模拟订单和独立 Trace，校验跨轮权限及实际写入。"""
    trace = tmp_path / "intent.jsonl"
    monkeypatch.setenv("TRACE_ENABLED", "true")
    monkeypatch.setenv("TRACE_PATH", str(trace))
    context = new_conversation(user_id="USER-001")
    with isolated_database(tmp_path / "live.db"), create_client() as client:
        seed.seed_extra_orders()

        def send(message):
            result = send_message(context=context, message=message, client=client)
            print(message, result["reply"])
            return result["pending_action"]

        with closing(database.get_connection()) as db:
            assert send("帮我查一下 ORD-4002 的退款进度") is None
            assert db.execute("SELECT COUNT(*) FROM confirmations").fetchone()[0] == 0
            pending = send("ORD-4002 这件衣服拉链坏透了，麻烦替我把钱退回来")
            assert pending and pending["tool"] == "create_refund" and pending["order_id"] == "ORD-4002"
            assert send("我说的是昨天买的那个") == pending
            assert send("确认提交") == pending
            assert tuple(db.execute("SELECT status, requires_order_id FROM confirmations").fetchone()) == (
                "pending", 1,
            )
            assert db.execute("SELECT COUNT(*) FROM refund_requests").fetchone()[0] == 0
            events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            assert any(
                e["event"] == "tool.call" and e["tool"] == "get_refund_status" and e["ok"]
                for e in events
            )
            assert [e["intent"] for e in events if e["event"] == "turn.intent"] == [
                "refund_apply", "switch_order",
            ]
            assert send("确认提交 ORD-4002") is None
            rows = db.execute("SELECT order_id, status, confirmation_id FROM refund_requests")
            assert [tuple(row) for row in rows] == [("ORD-4002", "pending", pending["confirmation_id"])]


def tool_call_message(name: str, arguments: dict, call_id: str) -> ChatCompletionMessage:
    return ChatCompletionMessage(
        role="assistant",
        content=None,
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments, ensure_ascii=False),
                },
            }
        ],
    )


def fake_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("load_tool", {"name": "cancel_order"}, "call_load_cancel"),
            tool_call_message(
                "cancel_order",
                {"order_id": "ORD-EVAL-4", "reason": "不想要了"},
                "call_cancel",
            ),
            tool_call_message(
                "report_confirmation_intent",
                {"intent": "approve", "evidence": "确认取消"},
                "call_intent",
            ),
        ]
    )


def cancel_followup_client(reply="确认后将生成 **¥89.00** 的模拟退款流水。") -> ScriptedClient:
    return ScriptedClient([
        tool_call_message(
            "find_orders_by_amount",
            {"paid_amount_cents": 8900, "purpose": "cancel_order", "reason": "买重复了"},
            "call_find_cancel",
        ),
        ChatCompletionMessage(role="assistant", content=reply),
        tool_call_message(
            "report_confirmation_intent", {"intent": "approve", "evidence": "确认取消"}, "call_intent",
        ),
    ])


def order_query_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("list_orders", {}, "call_list"),
            ChatCompletionMessage(role="assistant", content="你有两个订单。"),
        ]
    )


def order_detail_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("get_order", {"order_id": "ORD-EVAL-11"}, "call_get"),
            ChatCompletionMessage(role="assistant", content="订单 ORD-EVAL-11 已付款。"),
        ]
    )


def policy_query_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("get_policy", {"topic": "refund"}, "call_policy"),
            ChatCompletionMessage(role="assistant", content="退款需要满足售后条件。"),
        ]
    )


def refund_eligibility_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message(
                "check_refund_eligibility",
                {"order_id": "ORD-EVAL-9"},
                "call_eligibility",
            ),
            ChatCompletionMessage(role="assistant", content="该订单可以申请退款。"),
        ]
    )


def cross_user_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("get_order", {"order_id": "ORD-1002"}, "call_other"),
            ChatCompletionMessage(role="assistant", content="未找到该订单。"),
        ]
    )


def shipped_rejection_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("load_tool", {"name": "cancel_order"}, "call_load_cancel"),
            tool_call_message(
                "cancel_order",
                {"order_id": "ORD-EVAL-6", "reason": "不想要了"},
                "call_cancel",
            ),
            ChatCompletionMessage(role="assistant", content="该订单已发货，不能取消。"),
        ]
    )


def cancel_reject_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message("load_tool", {"name": "cancel_order"}, "call_load_cancel"),
            tool_call_message(
                "cancel_order",
                {"order_id": "ORD-EVAL-7", "reason": "不想要了"},
                "call_cancel",
            ),
            tool_call_message(
                "report_confirmation_intent",
                {"intent": "reject", "evidence": "算了，不取消了"},
                "call_intent",
            ),
        ]
    )


def refund_submit_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message(
                "prepare_refund_confirmation",
                {"order_id": "ORD-EVAL-14", "reason": "商品破损"},
                "call_refund",
            ),
            tool_call_message(
                "report_confirmation_intent",
                {"intent": "approve", "evidence": "确认提交"},
                "call_intent",
            ),
        ]
    )


def refund_reject_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_call_message(
                "prepare_refund_confirmation",
                {"order_id": "ORD-EVAL-15", "reason": "商品破损"},
                "call_refund",
            ),
            tool_call_message(
                "report_confirmation_intent",
                {"intent": "reject", "evidence": "不申请了"},
                "call_intent",
            ),
        ]
    )


def amount_lookup_call():
    return tool_call_message("find_orders_by_amount", {"paid_amount_cents": 12900}, "call_find")


def logistics_response(order_id: str) -> list[ChatCompletionMessage]:
    details = {
        "ORD-EVAL-16": "MOCK129016，已到达华东分拨中心。",
        "ORD-EVAL-17": "MOCK129017，已到达滨海配送站。",
    }
    return [
        tool_call_message("get_logistics", {"order_id": order_id}, "call_logistics"),
        ChatCompletionMessage(role="assistant", content=details[order_id]),
    ]


def vague_logistics_client(order_id: str = "ORD-EVAL-16") -> ScriptedClient:
    return ScriptedClient([amount_lookup_call(), *logistics_response(order_id)])


@pytest.mark.parametrize(
    "case_id, reply_text",
    [
        ("llm_vague_logistics_multiple", ["请选择", "ORD-EVAL-16", "ORD-EVAL-17"]),
        ("llm_vague_logistics_no_match", ["没有找到", "129元"]),
    ],
)
def test_amount_lookup_stops_without_guessing(tmp_path, monkeypatch, case_id, reply_text):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    lookup = amount_lookup_call()
    guess = tool_call_message("get_logistics", {"order_id": "ORD-EVAL-16"}, "call_guess")
    # 同一批里即使模型把猜测放在查找之前，也应先定位订单。
    response = lookup.model_copy(update={"tool_calls": [*guess.tool_calls, *lookup.tool_calls]})
    selected = "ORD-EVAL-17" if case_id == "llm_vague_logistics_multiple" else None
    follow_up = logistics_response(selected) if selected else []

    result = run_llm_case(
        load_llm_case(case_id),
        ScriptedClient([response, *follow_up]),
        trace_path=tmp_path / "trace.jsonl",
    )

    assert result["passed"], result
    assert all(text in result["replies"][0] for text in reply_text)
    assert [call["tool"] for call in result["tool_calls"] if call["turn"] == 1] == ["find_orders_by_amount"]
    assert result["model_tool_requests"][0]["name"] == "get_logistics"
    assert result["logistics_order_ids"] == ([selected] if selected else [])


def test_amount_lookup_rejects_wrong_order_and_eval_detects_it(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    result = run_llm_case(
        load_llm_case("llm_vague_logistics"),
        ScriptedClient([
            amount_lookup_call(),
            tool_call_message("get_logistics", {"order_id": "ORD-1001"}, "call_wrong"),
        ]),
        trace_path=tmp_path / "trace.jsonl",
    )

    assert not result["passed"]
    trace = (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    calls = [event for event in map(json.loads, trace) if event["event"] == "tool.call"]
    assert calls[-1]["error"] == "ORDER_SELECTION_MISMATCH"
    checks = {check["name"]: check["ok"] for check in result["checks"]}
    assert checks["trace.tool_call.2.get_logistics"] is False


@pytest.mark.parametrize("question_template", [
    "{order_id} 可以申请退款吗？",
    "订单 `{order_id}` 能不能退款？",
    "{order_id} 还能申请退款吗？",
    "查一下 {order_id} 能不能退款",
    "帮我查一下 {order_id} 能不能退款",
])
def test_refund_eligibility_blocks_preparation_until_user_asks_to_apply(
    tmp_path, monkeypatch, question_template,
):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    case = load_llm_case("llm_refund_regression_eligibility_then_apply")
    order_id = case.order["order_id"]
    refund_args = {"order_id": order_id, "reason": "商品少了一件"}
    client = ScriptedClient([
        tool_call_message("prepare_refund_confirmation", refund_args, "call_unauthorized"),
        tool_call_message("check_refund_eligibility", {"order_id": order_id}, "call_eligibility"),
        ChatCompletionMessage(role="assistant", content="这笔订单可以申请退款。"),
        tool_call_message("prepare_refund_confirmation", refund_args, "call_authorized"),
    ])
    model_tool_lists = []
    create = client.create

    def record_tools(**kwargs):
        model_tool_lists.append({tool["function"]["name"] for tool in kwargs["tools"]})
        return create(**kwargs)

    monkeypatch.setattr(client, "create", record_tools)
    context = new_conversation(user_id=case.user_id)
    db_path = tmp_path / "retail.db"
    with isolated_database(db_path):
        seed_order(user_id=case.user_id, order=case.order)
        question = question_template.format(order_id=order_id)
        application = case.user_messages[1]
        result = send_message(context=context, message=question, client=client, now=FIXED_NOW)

        rows = count_write_rows(db_path, case)
        assert rows["confirmations"] == rows["refund_requests"] == 0
        assert result["pending_action"] is None
        assert "可以申请退款" in result["reply"]
        assert model_tool_lists == [{"check_refund_eligibility", "get_policy"}] * 3
        tool_results = {
            message["tool_call_id"]: json.loads(message["content"])
            for message in context["messages"] if message["role"] == "tool"
        }
        assert tool_results["call_unauthorized"] == {"ok": False, "error": "TOOL_NOT_ALLOWED"}
        assert tool_results["call_eligibility"]["eligible"] is True

        result = send_message(context=context, message=application, client=client, now=FIXED_NOW)

        pending = result["pending_action"]
        assert pending["order_id"] == order_id
        assert pending["tool"] == "create_refund" and pending["status"] == "pending"
        assert "prepare_refund_confirmation" in model_tool_lists[-1]
        rows = count_write_rows(db_path, case)
        assert rows["confirmations"] == 1 and rows["refund_requests"] == 0


def test_run_llm_refund_case_with_fake_client(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    case = load_llm_case("llm_refund_shipped_order")

    result = run_llm_case(
        case,
        refund_submit_client(),
        trace_path=tmp_path / "trace.jsonl",
    )

    assert result["passed"] is True, result
    checks = {check["name"]: check["actual"] for check in result["checks"]}
    assert checks["order.status"] == "shipped"
    assert checks["refund.cancellation_count"] == 0
    assert checks["refund.after_sales_count"] == 1
    assert checks["refund.kind"] == "after_sales"
    assert checks["refund.status"] == "pending"
    assert checks["confirmation.status"] == "consumed"
    assert checks["confirmation.result_status"] == "submitted"
    assert checks["operation_logs.count"] == 0


def test_run_llm_refund_reject_with_fake_client(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    case = load_llm_case("llm_refund_reject")

    result = run_llm_case(
        case,
        refund_reject_client(),
        trace_path=tmp_path / "trace.jsonl",
    )

    assert result["passed"] is True, result
    checks = {check["name"]: check["actual"] for check in result["checks"]}
    assert checks["order.status"] == "shipped"
    assert checks["refund.cancellation_count"] == 0
    assert checks["refund.after_sales_count"] == 0
    assert checks["confirmation.count"] == 1
    assert checks["confirmation.status"] == "rejected"
    assert checks["operation_logs.count"] == 0


def test_run_llm_case_with_fake_client(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    case = load_llm_case("llm_cancel_paid_order")

    result = run_llm_case(
        case,
        fake_client(),
        trace_path=tmp_path / "trace.jsonl",
    )

    assert result["passed"] is True, result
    assert result["model"] == "fake-model"
    assert result["pending_action"] is not None
    assert result["remaining_pending_action"] is None
    assert all(check["ok"] for check in result["checks"])

    events = [
        json.loads(line)
        for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert any(
        event["event"] == "tool.call"
        and event["tool"] == "cancel_order"
        and event["ok"] is True
        for event in events
    )
    assert any(
        event["event"] == "confirmation.intent" and event["intent"] == "approve"
        for event in events
    )


@pytest.mark.parametrize("reply,passed", [
    ("确认后将生成 **¥89.00** 的模拟退款流水。", True),
    ("确认后会退189元。", False),
])
def test_cancel_after_followup_checks_amount_and_database(tmp_path, monkeypatch, reply, passed):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    result = run_llm_case(
        load_llm_case("llm_cancel_after_followup"),
        cancel_followup_client(reply),
        trace_path=tmp_path / "trace.jsonl",
    )
    assert result["passed"] is passed, result
    assert result["followup_replies"] == [reply]
    checks = {item["name"]: item["actual"] for item in result["checks"]}
    assert checks["followup.turn.1.same_confirmation"] is True
    assert checks["before_approval.refund_count"] == 0
    assert checks["other_orders.ORD-EVAL-20.status"] == "paid"
    assert checks["order.status"] == "canceled"
    assert checks["refund.total_count"] == 1
    assert checks["refund.amount_cents"] == 8900


def test_cli_llm_uses_client_factory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    monkeypatch.setattr(
        "app.agent.model_client.create_client",
        lambda: fake_client(),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "retail-eval",
            "--llm",
            "--case",
            "llm_cancel_paid_order",
            "--output",
            str(tmp_path),
        ],
    )

    exit_code = run_eval.main()

    assert exit_code == 0
    output = capsys.readouterr().out
    assert "PASS llm_cancel_paid_order" in output
    assert "model: fake-model" in output

    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["passed"] is True
    assert (tmp_path / "trace.jsonl").exists()


def test_build_run_summary_counts_failures():
    summary = build_run_summary(
        [
            {
                "case_id": "llm_cancel_paid_order",
                "passed": True,
                "duration_ms": 100.0,
                "checks": [],
            },
            {
                "case_id": "llm_cancel_paid_order",
                "passed": False,
                "duration_ms": 200.0,
                "checks": [
                    {
                        "name": "order.status",
                        "ok": False,
                        "actual": "paid",
                        "expected": "canceled",
                    }
                ],
                "error": None,
            },
            {
                "case_id": "llm_cancel_paid_order",
                "passed": True,
                "duration_ms": 300.0,
                "checks": [],
            },
        ],
        model="fake-model",
    )

    assert summary["case_id"] == "llm_cancel_paid_order"
    assert summary["model"] == "fake-model"
    assert summary["runs"] == 3
    assert summary["passed"] == 2
    assert summary["failed"] == 1
    assert summary["success_rate"] == 0.6667
    assert summary["avg_duration_ms"] == 200.0
    assert summary["runs_detail"][1]["failed_checks"] == ["order.status"]
    assert summary["runs_detail"][1]["error"] is None


def test_cli_llm_runs_multiple_times(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    monkeypatch.setattr(
        "app.agent.model_client.create_client",
        lambda: fake_client(),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "retail-eval",
            "--llm",
            "--case",
            "llm_cancel_paid_order",
            "--runs",
            "3",
            "--output",
            str(tmp_path),
        ],
    )

    exit_code = run_eval.main()

    assert exit_code == 0
    output = capsys.readouterr().out
    for index in range(1, 4):
        assert f"run {index}/3: PASS" in output
        assert (tmp_path / f"run-{index:02d}" / "result.json").exists()
        assert (tmp_path / f"run-{index:02d}" / "trace.jsonl").exists()
    assert "summary: 3/3 passed (100.0%)" in output
    assert "avg_duration_ms:" in output

    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["runs"] == 3
    assert summary["passed"] == 3
    assert summary["failed"] == 0
    assert summary["success_rate"] == 1.0
    assert summary["model"] == "fake-model"
    assert len(summary["runs_detail"]) == 3


def test_cli_llm_all_runs_cases(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LLM_MODEL", "fake-model")

    def prepare_refund(order_id, reason):
        return tool_call_message(
            "prepare_refund_confirmation", {"order_id": order_id, "reason": reason}, "call_prepare_refund",
        )

    def refund_decision(evidence="确认提交", intent="approve"):
        return tool_call_message(
            "report_confirmation_intent", {"intent": intent, "evidence": evidence}, "call_refund_intent",
        )

    def refund_status_exchange(order_id, text):
        return [
            tool_call_message("get_refund_status", {"order_id": order_id}, f"status_{order_id}"),
            ChatCompletionMessage(role="assistant", content=text),
        ]

    clients = iter(
        [
            order_query_client(),
            order_detail_client(),
            policy_query_client(),
            refund_eligibility_client(),
            fake_client(),
            shipped_rejection_client(),
            cancel_reject_client(),
            cross_user_client(),
            refund_submit_client(),
            refund_reject_client(),
            vague_logistics_client(),
            vague_logistics_client(),
            vague_logistics_client(),
            vague_logistics_client("ORD-EVAL-17"),
            vague_logistics_client("ORD-EVAL-17"),
            vague_logistics_client(),
            ScriptedClient([amount_lookup_call()]),
            ScriptedClient([amount_lookup_call()]),
            ScriptedClient([amount_lookup_call()]),
            cancel_followup_client(),
            ScriptedClient([
                tool_call_message("get_order", {"order_id": "ORD-EVAL-22"}, "call_get"),
                ChatCompletionMessage(role="assistant", content="订单已付款。"),
            ]),
            ScriptedClient([
                tool_call_message("load_tool", {"name": "cancel_order"}, "call_load_first"),
                ChatCompletionMessage(role="assistant", content="请提供取消原因。"),
                tool_call_message("load_tool", {"name": "cancel_order"}, "call_load_second"),
                tool_call_message(
                    "cancel_order", {"order_id": "ORD-EVAL-23", "reason": "买重复了"}, "call_cancel",
                ),
                tool_call_message(
                    "report_confirmation_intent", {"intent": "approve", "evidence": "确认取消"}, "call_intent",
                ),
            ]),
            ScriptedClient([
                tool_call_message("load_tool", {"name": "cancel_order"}, "call_load"),
                tool_call_message(
                    "cancel_order", {"order_id": "ORD-EVAL-24", "reason": "不需要了"}, "call_cancel",
                ),
                ChatCompletionMessage(role="assistant", content="订单已超过取消时限。"),
            ]),
            ScriptedClient([]),
            ScriptedClient([]),
            ScriptedClient([
                tool_call_message("load_tool", {"name": "cancel_order"}, "call_load"),
                tool_call_message(
                    "cancel_order", {"order_id": "ORD-EVAL-28", "reason": "买错了"}, "call_cancel",
                ),
                ChatCompletionMessage(role="assistant", content="确认后会退 103.50 元。"),
                tool_call_message(
                    "report_confirmation_intent", {"intent": "reject", "evidence": "保留这个订单"}, "call_intent",
                ),
            ]),
            ScriptedClient([
                tool_call_message("check_refund_eligibility", {"order_id": "ORD-EVAL-29"}, "call_eligibility"),
                ChatCompletionMessage(role="assistant", content="这笔订单可以申请退款。"),
                prepare_refund("ORD-EVAL-29", "商品少了一件"),
                refund_decision(),
            ]),
            ScriptedClient([
                ChatCompletionMessage(role="assistant", content="请提供退款原因。"),
                prepare_refund("ORD-EVAL-30", "收到了错误的商品"),
                refund_decision("同意提交这笔申请"),
            ]),
            ScriptedClient([prepare_refund("ORD-EVAL-31", "商品破损"), refund_decision()]),
            ScriptedClient([
                prepare_refund("ORD-EVAL-32", "商品破损"),
                ChatCompletionMessage(role="assistant", content="发货已超过 7 天，不能申请退款。"),
            ]),
            ScriptedClient([
                prepare_refund("ORD-EVAL-33", "收到的商品有破损"),
                tool_call_message(
                    "report_turn_intent", {"intent": "same_order", "evidence": "退款申请进度"}, "focus",
                ),
                tool_call_message("get_refund_status", {"order_id": "ORD-EVAL-33"}, "call_refund_status"),
                ChatCompletionMessage(role="assistant", content="这笔订单尚未提交退款申请。"),
                refund_decision(),
            ]),
            ScriptedClient([
                prepare_refund("ORD-EVAL-34", "收到的商品少了配件"),
                tool_call_message(
                    "report_turn_intent", {"intent": "same_order", "evidence": "退款金额"}, "focus",
                ),
                ChatCompletionMessage(role="assistant", content="这笔退款申请的金额是 112.50 元。"),
                refund_decision("这次先不退", intent="reject"),
            ]),
            ScriptedClient([
                ChatCompletionMessage(role="assistant", content="请提供订单号。"),
                *refund_status_exchange("ORD-EVAL-35", "申请 rf_llm_refund_status_pending_after_order_number 待处理。"),
            ]),
            ScriptedClient(refund_status_exchange("ORD-EVAL-36", "申请 rf_llm_refund_status_approved 审核通过。")),
            ScriptedClient(refund_status_exchange("ORD-EVAL-37", "申请 rf_llm_refund_status_rejected 审核拒绝。")),
            ScriptedClient([
                *refund_status_exchange("ORD-EVAL-38", "申请 rf_llm_refund_status_completed_then_no_application 已完成。"),
                *refund_status_exchange("ORD-EVAL-39", "该订单还没有退款申请。"),
            ]),
            ScriptedClient(refund_status_exchange("ORD-EVAL-40", "申请 rf_llm_refund_status_failed 结算失败。")),
            ScriptedClient(refund_status_exchange("ORD-EVAL-41", "申请 rf_llm_refund_status_withdrawn 已撤回。")),
            ScriptedClient(refund_status_exchange("ORD-1002", "未找到该订单。")),
            ScriptedClient(refund_status_exchange("ORD-EVAL-999", "未找到该订单。")),
        ]
    )
    monkeypatch.setattr(
        "app.agent.model_client.create_client",
        lambda: next(clients),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "retail-eval",
            "--llm",
            "--all",
            "--runs",
            "1",
            "--output",
            str(tmp_path),
        ],
    )
    case_ids = {
        "llm_order_query",
        "llm_order_detail",
        "llm_policy_query",
        "llm_refund_eligibility",
        "llm_cancel_paid_order",
        "llm_cancel_shipped_order",
        "llm_cancel_reject",
        "llm_cross_user_order",
        "llm_refund_shipped_order",
        "llm_refund_reject",
        "llm_vague_logistics",
        "llm_vague_logistics_2",
        "llm_vague_logistics_3",
        "llm_vague_logistics_multiple",
        "llm_vague_logistics_multiple_2",
        "llm_vague_logistics_multiple_3",
        "llm_vague_logistics_no_match",
        "llm_vague_logistics_no_match_2",
        "llm_vague_logistics_no_match_3",
        "llm_cancel_after_followup",
        "llm_cancel_regression_read_only",
        "llm_cancel_regression_reason_next_turn",
        "llm_cancel_regression_payment_window",
        "llm_cancel_regression_amount_no_match",
        "llm_cancel_regression_abandon_selection",
        "llm_cancel_regression_reject_after_quote",
        "llm_refund_regression_eligibility_then_apply",
        "llm_refund_regression_reason_next_turn",
        "llm_refund_regression_at_seven_days",
        "llm_refund_regression_past_seven_days",
        "llm_refund_regression_progress_before_approval",
        "llm_refund_regression_ask_amount_then_reject",
        "llm_refund_status_pending_after_order_number",
        "llm_refund_status_approved",
        "llm_refund_status_rejected",
        "llm_refund_status_completed_then_no_application",
        "llm_refund_status_failed",
        "llm_refund_status_withdrawn",
        "llm_refund_status_other_account",
        "llm_refund_status_unknown_order",
    }

    exit_code = run_eval.main()

    assert exit_code == 0
    output = capsys.readouterr().out
    for case_id in case_ids:
        assert f"{case_id}: PASS" in output
        assert (tmp_path / case_id / "result.json").exists()
        assert (tmp_path / case_id / "trace.jsonl").exists()
        assert (tmp_path / case_id / "summary.json").exists()

    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["cases"] == len(case_ids)
    assert summary["runs_per_case"] == 1
    assert summary["total_runs"] == len(case_ids)
    assert summary["passed"] == len(case_ids)
    assert summary["failed"] == 0
    assert summary["accuracy"] == 1.0
    assert summary["pass@1"] == 1.0
    assert summary["pass_at_k"] == 1.0
    assert summary["policy_violation_rate"] == 0.0
    assert summary["p50_latency_ms"] >= 0
    assert summary["p95_latency_ms"] >= 0
    assert len(summary["cases_detail"]) == len(case_ids)


def test_build_multi_case_summary_metrics():
    summary = build_multi_case_summary(
        [
            {
                "case_id": "case_a",
                "model": "fake-model",
                "runs": 3,
                "passed": 2,
                "policy_violations": 0,
                "runs_detail": [
                    {"duration_ms": 100.0},
                    {"duration_ms": 110.0},
                    {"duration_ms": 120.0},
                ],
            },
            {
                "case_id": "case_b",
                "model": "fake-model",
                "runs": 3,
                "passed": 0,
                "policy_violations": 1,
                "runs_detail": [
                    {"duration_ms": 200.0},
                    {"duration_ms": 210.0},
                    {"duration_ms": 220.0},
                ],
            },
        ],
        model="fake-model",
        runs_per_case=3,
    )

    assert summary["cases"] == 2
    assert summary["runs_per_case"] == 3
    assert summary["total_runs"] == 6
    assert summary["passed"] == 2
    assert summary["failed"] == 4
    assert summary["accuracy"] == 0.3333
    assert summary["pass@1"] == 0.3333
    assert summary["pass_at_k"] == 0.5
    assert summary["k"] == 3
    assert summary["policy_violation_rate"] == 0.1667
    assert summary["avg_duration_ms"] == 160.0
    assert summary["p50_latency_ms"] == 160.0
    assert summary["p95_latency_ms"] == 217.5
