"""使用离线模型和独立 SQLite 文件演示物流任务断点续跑。"""

import argparse
import os
from contextlib import closing
from pathlib import Path

from openai.types.chat import ChatCompletionMessage

from app.harness import conversation, runtime
from app.storage import database
from app.storage.seed import seed_orders
from scripts import demo_chat


def offline_model(client, messages, tools):
    if messages[-1] != {"role": "user", "content": "帮我查 129 元那笔订单的物流"}:
        return ChatCompletionMessage(role="assistant", content="请输入：帮我查 129 元那笔订单的物流")
    return ChatCompletionMessage(
        role="assistant",
        tool_calls=[{
            "id": "demo_find_order",
            "type": "function",
            "function": {"name": "find_orders_by_amount", "arguments": '{"paid_amount_cents":12900}'},
        }],
    )


def seed_demo_logistics() -> None:
    seed_orders()
    with closing(database.get_connection()) as conn, conn:
        conn.execute("""
            INSERT INTO shipments (order_id, user_id, carrier, tracking_number)
            VALUES ('ORD-2001', 'USER-001', '模拟速递', 'MOCK2001001')
            ON CONFLICT(order_id) DO NOTHING
        """)
        conn.execute("""
            INSERT INTO logistics_events (event_id, order_id, user_id, occurred_at, description)
            VALUES ('mock_2001_transit', 'ORD-2001', 'USER-001',
                    '2026-10-27T04:00:00+00:00', '模拟：到达分拨中心')
            ON CONFLICT(event_id) DO NOTHING
        """)


def main() -> None:
    parser = argparse.ArgumentParser(description="演示 129 元订单的物流任务断点续跑")
    parser.add_argument("--db", required=True, type=Path, help="独立的演示数据库文件")
    parser.add_argument("--interrupt-after-lookup", action="store_true", help="检查点提交后立即中断进程")
    args = parser.parse_args()
    database.DB_PATH = args.db.resolve()
    os.environ["TRACE_ENABLED"] = "true"
    os.environ["TRACE_PATH"] = f"{database.DB_PATH}.jsonl"
    database.init_db()
    seed_demo_logistics()

    demo_chat.create_client = lambda: None
    runtime.request_model = offline_model
    if args.interrupt_after_lookup:
        emit_trace = conversation.emit_trace

        def trace_and_interrupt(event, **fields):
            emit_trace(event, **fields)
            if event == "task.checkpoint_saved":
                print("\n检查点已提交，模拟进程中断。", flush=True)
                os._exit(75)

        conversation.emit_trace = trace_and_interrupt

    print("离线演示。新对话请输入「帮我查 129 元那笔订单的物流」。")
    demo_chat.main([])


if __name__ == "__main__":
    main()
