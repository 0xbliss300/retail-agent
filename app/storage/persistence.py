"""持久化完整对话和待续跑的任务检查点。"""

import json
from datetime import UTC, datetime, timedelta

from app.storage.database import get_connection

CONVERSATION_TTL = timedelta(minutes=10)


def _is_resumable(updated_at: str, now: datetime) -> bool:
    """聊天恢复期限独立于业务操作的确认有效期。"""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now 必须包含时区")
    return now < datetime.fromisoformat(updated_at) + CONVERSATION_TTL


class ConversationConflict(RuntimeError):
    """对话已被其他保存操作更新，或预期的对话不存在。"""


def list_conversations(*, user_id: str, now: datetime) -> list[dict]:
    """按最近更新时间列出本人未过期的对话摘要，不读取完整消息。"""
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id 不能为空")
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT session_id, thread_id, title, created_at, updated_at,
                   task_checkpoint_json IS NOT NULL AS has_task_checkpoint
            FROM chat_threads
            WHERE user_id = ?
            ORDER BY updated_at DESC, rowid DESC
            """,
            (user_id,),
        ).fetchall()
        return [dict(row) for row in rows if _is_resumable(row["updated_at"], now)]
    finally:
        conn.close()


def save_conversation(
    *,
    user_id: str,
    session_id: str,
    thread_id: str,
    messages: list,
    now: datetime,
    expected_version: int,
    cancel_selection: dict | None = None,
    last_queried_order_id: str | None = None,
    pending_clarification: dict | None = None,
    logistics_candidate_order_ids: list[str] | None = None,
    task_checkpoint: dict | None = None,
    completed_checkpoint_run_id: str | None = None,
) -> int:
    """按版本保存完整历史，检查点与最终回复各自通过一次提交写入。"""
    context = {
        "user_id": user_id,
        "session_id": session_id,
        "thread_id": thread_id,
    }
    if not all(
        isinstance(value, str) and value.strip()
        for value in context.values()
    ):
        raise ValueError("用户、会话和线程编号不能为空")

    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("expected_version 必须是非负整数")
    if completed_checkpoint_run_id is not None and (expected_version == 0 or task_checkpoint is not None):
        raise ValueError("完成检查点时必须更新已有对话")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now 必须包含时区")

    if (
        not isinstance(messages, list)
        or not messages
        or not all(isinstance(message, dict) for message in messages)
        or messages[0].get("role") != "system"
        or (messages[-1].get("role") != "assistant" and not (task_checkpoint and len(messages) == 1))
        or messages[-1].get("tool_calls")
    ):
        raise ValueError("只能保存以助手最终回复结束的完整轮次")

    first_question = next(
        (
            message.get("content")
            for message in messages
            if message.get("role") == "user"
        ),
        task_checkpoint["messages"][0]["content"] if task_checkpoint else None,
    )
    if not isinstance(first_question, str) or not first_question.strip():
        raise ValueError("对话必须包含用户问题")

    timestamp = now.astimezone(UTC).isoformat()
    new_version = expected_version + 1
    record = {
        **context,
        "title": " ".join(first_question.split())[:60],
        "messages_json": json.dumps(messages, ensure_ascii=False),
        "cancel_selection_json": (
            json.dumps(cancel_selection, ensure_ascii=False) if cancel_selection is not None else None
        ),
        "last_queried_order_id": last_queried_order_id,
        "pending_clarification_json": (
            json.dumps(pending_clarification, ensure_ascii=False)
            if pending_clarification is not None else None
        ),
        "logistics_candidate_order_ids_json": (
            json.dumps(logistics_candidate_order_ids, ensure_ascii=False)
            if logistics_candidate_order_ids is not None else None
        ),
        "task_checkpoint_json": json.dumps(task_checkpoint, ensure_ascii=False) if task_checkpoint else None,
        "completed_checkpoint_run_id": completed_checkpoint_run_id,
        "version": new_version,
        "expected_version": expected_version,
        "timestamp": timestamp,
    }

    conn = get_connection()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")

            if expected_version == 0:
                cursor = conn.execute(
                    """
                    INSERT INTO chat_threads (
                        user_id, session_id, thread_id,
                        title, messages_json, cancel_selection_json,
                        last_queried_order_id, pending_clarification_json, logistics_candidate_order_ids_json,
                        task_checkpoint_json, version,
                        created_at, updated_at
                    )
                    VALUES (
                        :user_id, :session_id, :thread_id,
                        :title, :messages_json, :cancel_selection_json,
                        :last_queried_order_id, :pending_clarification_json, :logistics_candidate_order_ids_json,
                        :task_checkpoint_json, :version,
                        :timestamp, :timestamp
                    )
                    ON CONFLICT(user_id, session_id, thread_id)
                    DO NOTHING
                    """,
                    record,
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE chat_threads
                    SET title = :title,
                        messages_json = :messages_json,
                        cancel_selection_json = :cancel_selection_json,
                        last_queried_order_id = :last_queried_order_id,
                        pending_clarification_json = :pending_clarification_json,
                        logistics_candidate_order_ids_json = :logistics_candidate_order_ids_json,
                        task_checkpoint_json = :task_checkpoint_json,
                        completed_checkpoint_run_id = :completed_checkpoint_run_id,
                        version = :version,
                        updated_at = :timestamp
                    WHERE user_id = :user_id
                      AND session_id = :session_id
                      AND thread_id = :thread_id
                      AND version = :expected_version
                      AND (
                        (:completed_checkpoint_run_id IS NULL AND task_checkpoint_json IS NULL)
                        OR json_extract(task_checkpoint_json, '$.run_id') = :completed_checkpoint_run_id
                      )
                    """,
                    record,
                )

            if cursor.rowcount != 1:
                raise ConversationConflict(
                    "对话版本已变化或记录不存在，请重新读取后再保存。"
                )

        return new_version
    finally:
        conn.close()


def load_conversation(
    *,
    user_id: str,
    session_id: str,
    thread_id: str,
    now: datetime | None = None,
) -> dict | None:
    """按身份读取快照；恢复时传 now 排除过期记录，省略时可检查原始存档。"""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT title, messages_json, cancel_selection_json, last_queried_order_id,
                   pending_clarification_json, logistics_candidate_order_ids_json,
                   task_checkpoint_json, completed_checkpoint_run_id, version, created_at, updated_at
            FROM chat_threads
            WHERE user_id = ?
              AND session_id = ?
              AND thread_id = ?
            """,
            (user_id, session_id, thread_id),
        ).fetchone()
        if row is None:
            return None
        if now is not None and not _is_resumable(row["updated_at"], now):
            return None

        result = dict(row)
        messages = json.loads(result.pop("messages_json"))
        selection_json = result.pop("cancel_selection_json")
        clarification_json = result.pop("pending_clarification_json")
        candidate_ids_json = result.pop("logistics_candidate_order_ids_json")
        checkpoint_json = result.pop("task_checkpoint_json")
        result["pending_clarification"] = (
            json.loads(clarification_json) if clarification_json is not None else None
        )
        result["logistics_candidate_order_ids"] = (
            json.loads(candidate_ids_json) if candidate_ids_json is not None else None
        )
        result["task_checkpoint"] = json.loads(checkpoint_json) if checkpoint_json is not None else None
        result["messages"] = messages
        # 老快照只在最后一条回复携带当前候选页。
        if selection_json is not None:
            result["cancel_selection"] = json.loads(selection_json)
        else:
            result["cancel_selection"] = messages[-1].get("cancel_selection") if messages else None
        return result
    finally:
        conn.close()
