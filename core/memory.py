import json
import time
from datetime import datetime

from core.db import connect, db_path


def init_db():
    """Create the database (and import old JSONL/MEMORY.md data) if needed."""
    with connect():
        pass
    print(f"  [Storage] SQLite: {db_path()}")


def message_from_row(row) -> dict:
    m = {"id": row["id"], "role": row["role"], "content": row["content"], "timestamp": row["timestamp"]}
    if row["tools"]:
        m["tools"] = json.loads(row["tools"])
    return m


def load_messages(user_id: str) -> list[dict]:
    """All stored messages for a user, oldest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, role, content, tools, timestamp FROM messages"
            " WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
    return [message_from_row(r) for r in rows]


# ---------------------------------------------------------------------------
# Long-term memory (one per user; used to be a single global MEMORY.md)
# ---------------------------------------------------------------------------


def get_memory(user_id: str) -> str:
    with connect() as conn:
        row = conn.execute(
            "SELECT content FROM memories WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row["content"] if row else ""


def set_memory(user_id: str, content: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO memories (user_id, content, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET content = excluded.content,"
            " updated_at = excluded.updated_at",
            (user_id, content, datetime.now().isoformat(timespec="seconds")),
        )


MAX_TOOL_RESULT_CHARS = 800


def tool_records(traces) -> list[dict]:
    """Turn runner ToolTraces into small JSON records for the session file.

    Results are truncated so one large tool output (a web page, a file) does
    not fill the session or the next turn's context.
    """
    records = []
    for t in traces or []:
        result = str(t.result)
        if len(result) > MAX_TOOL_RESULT_CHARS:
            result = result[:MAX_TOOL_RESULT_CHARS] + f"…（已截断，共 {len(str(t.result))} 字符）"
        records.append(
            {"name": t.name, "args": t.args, "result": result, "success": t.success}
        )
    return records


def format_tool_notes(tools: list[dict] | None) -> str:
    """Render saved tool records as text the model (or the summarizer) can read."""
    if not tools:
        return ""
    lines = ["[工具记录：这一轮调用过的工具和返回结果]"]
    for t in tools:
        args = json.dumps(t.get("args") or {}, ensure_ascii=False)
        status = "" if t.get("success", True) else "（失败）"
        lines.append(f"- {t.get('name')}({args}){status} → {t.get('result', '')}")
    return "\n".join(lines) + "\n\n"


def save_message(user_id: str, role: str, content: str, tools: list[dict] | None = None):
    with connect() as conn:
        conn.execute(
            "INSERT INTO messages (user_id, role, content, tools, timestamp, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                user_id,
                role,
                content,
                json.dumps(tools, ensure_ascii=False) if tools else None,
                datetime.now().strftime("%Y-%m-%d %H:%M"),
                time.time(),
            ),
        )

    # AI 回复完成后检查是否需要触发 Dream 压缩。
    # 放到后台线程执行，回复不用等两次额外的 LLM 调用。
    if role == "assistant":
        from core.memory_compressor import maybe_compress_async

        maybe_compress_async(user_id)


def load_history(user_id: str, limit: int = 20) -> list:
    messages = load_messages(user_id)

    # 过滤空 content
    messages = [m for m in messages if m.get("content")]

    # 过滤孤立的 user 消息（紧接着的下一条不是 assistant 的）
    # summary 条目直接保留，不参与孤立消息过滤
    cleaned = []
    for i, m in enumerate(messages):
        if m["role"] == "summary":
            cleaned.append(m)
            continue
        if m["role"] == "user":
            next_role = None
            for j in range(i + 1, len(messages)):
                if messages[j].get("content"):
                    next_role = messages[j]["role"]
                    break
            if next_role != "assistant":
                continue
        cleaned.append(m)

    # 历史应该以 assistant 结尾：本轮的新 user 消息会接在后面，user/assistant
    # 才能交替。（孤立的 user 消息上面已经过滤掉了。）以前这里会把最后一条
    # assistant 回复也删掉，导致 agent 看不到自己上一轮说了什么。

    # 取最近 limit 条，加时间戳到 content 里
    # summary 条目不计入 limit（它是背景知识，不是对话轮次）
    summaries = [m for m in cleaned if m["role"] == "summary"]
    non_summaries = [m for m in cleaned if m["role"] != "summary"]
    recent = non_summaries[-limit:]

    result = []
    # 先把所有 summary 展开成 user/assistant 对，放在最前面
    for m in summaries:
        ts = m.get("timestamp", "")
        prefix = f"[{ts}] " if ts else ""
        result.append({"role": "user", "content": f"{prefix}[对话摘要] {m['content']}"})
        result.append(
            {"role": "assistant", "content": "好的，我已了解之前的对话内容。"}
        )

    # 再放最近的完整对话
    for m in recent:
        ts = m.get("timestamp", "")
        body = format_tool_notes(m.get("tools")) + m["content"]
        content = f"[{ts}] {body}" if ts else body
        result.append({"role": m["role"], "content": content})

    return result


def clear_history(user_id: str):
    """Delete the conversation. Long-term memory is kept, as before."""
    with connect() as conn:
        conn.execute("DELETE FROM messages WHERE user_id = ?", (user_id,))
