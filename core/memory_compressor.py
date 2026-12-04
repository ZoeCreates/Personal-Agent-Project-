"""
Dream 机制 — 记忆压缩
当对话历史超过阈值时，把旧的对话压缩成一段摘要，保留最近的完整对话。
"""

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime

from core.db import connect, transaction
from core.memory import format_tool_notes, get_memory, load_messages, set_memory
from core.session_lock import session_key

COMPRESS_THRESHOLD = 30  # 超过这么多条消息就触发压缩
TOKEN_THRESHOLD = 8000  # 估算 token 数超过此值也触发压缩
KEEP_RECENT = 10  # 压缩时保留最近几条不动
IDLE_MINUTES = 15  # 用户空闲多少分钟后自动压缩

# 后台压缩：单个 worker 串行执行，回复不用等压缩里的 LLM 调用
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dream")
# 正在压缩的用户，避免同一用户重复排队或并发压缩
_in_progress: set[str] = set()
_in_progress_lock = threading.Lock()


def estimate_tokens(messages: list) -> int:
    """粗略估算 token 数（1 token ≈ 4 字符）"""
    total = 0
    for m in messages:
        content = m.get("content", "")
        if m.get("tools"):
            content = format_tool_notes(m["tools"]) + str(content)
        if isinstance(content, list):
            content = " ".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in content
            )
        total += len(str(content))
    return total // 4


def needs_compress(user_id: str) -> bool:
    """消息数 >= COMPRESS_THRESHOLD 或估算 token 数 >= TOKEN_THRESHOLD。"""
    with connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE user_id = ?", (user_id,)
        ).fetchone()[0]
    if count >= COMPRESS_THRESHOLD:
        return True
    # 条数不够时才做 token 估算
    return estimate_tokens(load_messages(user_id)) >= TOKEN_THRESHOLD


def maybe_compress(user_id: str) -> bool:
    """
    同步版本：检查是否需要压缩，需要则执行。
    返回 True 表示执行了压缩，False 表示无需压缩或已有压缩在进行。
    """
    if not needs_compress(user_id):
        return False
    return compress(user_id)


def _maybe_compress_logged(user_id: str) -> bool:
    try:
        return maybe_compress(user_id)
    except Exception as exc:  # 后台线程里的异常不能影响对话
        print(f"  [Dream] 用户 {user_id} 后台压缩失败：{exc}")
        return False


def maybe_compress_async(user_id: str) -> Future | None:
    """
    在后台线程检查并压缩，立即返回。
    该用户已有压缩在进行时直接跳过，返回 None。
    """
    with _in_progress_lock:
        if session_key(user_id) in _in_progress:
            return None
    return _executor.submit(_maybe_compress_logged, user_id)


def compress(user_id: str) -> bool:
    """
    执行压缩（同一用户同一时间只跑一个）：
    1. 读出全部历史（快照），记下要压缩的消息 id
    2. 不占写锁调用 LLM 生成摘要（耗时几秒，期间新消息可以照常写入）
    3. 一个事务里：确认这些 id 都还在，删掉它们，插入一条新摘要。
       压缩期间新写入的消息 id 不在删除列表里，不会被动到。
    4. 更新这个用户的长期记忆
    返回 True 表示写回了压缩结果。
    """
    key = session_key(user_id)
    with _in_progress_lock:
        if key in _in_progress:
            return False
        _in_progress.add(key)
    try:
        return _compress(user_id)
    finally:
        with _in_progress_lock:
            _in_progress.discard(key)


def _compress(user_id: str) -> bool:
    messages = load_messages(user_id)  # 快照

    # 跳过已有的 summary 条目，只对原始对话计数
    raw = [m for m in messages if m.get("role") != "summary"]
    to_compress = raw[:-KEEP_RECENT]  # 要压缩的旧对话
    to_keep_raw = raw[-KEEP_RECENT:]  # 保留的近期对话

    if not to_compress:
        return False

    print(
        f"  [Dream] 用户 {user_id}：压缩 {len(to_compress)} 条 → 摘要，保留最近 {len(to_keep_raw)} 条"
    )

    # 把已有的旧 summary 也纳入压缩范围，合并成一条，避免 summary 累积
    old_summaries = [m for m in messages if m.get("role") == "summary"]
    summary_text = _summarize(old_summaries + to_compress)

    replaced_ids = [m["id"] for m in old_summaries + to_compress]
    placeholders = ",".join("?" * len(replaced_ids))
    with transaction() as conn:
        still_there = conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE user_id = ? AND id IN ({placeholders})",
            (user_id, *replaced_ids),
        ).fetchone()[0]
        if still_there != len(replaced_ids):
            # 压缩期间会话被清空或改写（例如用户 /clear），放弃这次结果
            print(f"  [Dream] 用户 {user_id}：会话在压缩期间被修改，放弃本次压缩")
            return False
        conn.execute(
            f"DELETE FROM messages WHERE user_id = ? AND id IN ({placeholders})",
            (user_id, *replaced_ids),
        )
        conn.execute(
            "INSERT INTO messages (user_id, role, content, tools, timestamp, created_at)"
            " VALUES (?, 'summary', ?, NULL, ?, ?)",
            (user_id, summary_text, datetime.now().strftime("%Y-%m-%d %H:%M"), time.time()),
        )

    print(f"  [Dream] 完成，{len(replaced_ids)} 条消息合并成 1 条摘要")

    # 同步更新这个用户的长期记忆
    _update_memory_md(user_id, old_summaries + to_compress)
    return True


# ---------------------------------------------------------------------------
# 空闲自动压缩
# ---------------------------------------------------------------------------

_compactor_started = False
_compactor_lock = threading.Lock()


class IdleCompactor:
    """后台守护线程：每分钟扫描一次，对空闲超过 IDLE_MINUTES 且消息够多的用户触发 Dream 压缩。"""

    def __init__(self, interval: int = 60):
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="IdleCompactor"
        )

    def start(self):
        self._thread.start()
        print(f"  [Dream] 空闲检测已启动（{IDLE_MINUTES} 分钟无活动自动压缩）")

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(self._interval):
            self._check_all()

    def _check_all(self):
        cutoff = time.time() - IDLE_MINUTES * 60
        try:
            with connect() as conn:
                rows = conn.execute(
                    "SELECT user_id, MAX(created_at) AS last_at FROM messages"
                    " GROUP BY user_id HAVING COUNT(*) >= ? AND MAX(created_at) < ?",
                    (COMPRESS_THRESHOLD, cutoff),
                ).fetchall()
        except Exception:
            return
        for row in rows:
            try:
                idle_min = (time.time() - row["last_at"]) / 60
                print(f"  [Dream] 用户 {row['user_id']} 空闲 {idle_min:.0f} 分钟，触发自动压缩")
                compress(row["user_id"])
            except Exception:
                pass  # 不让异常中断整个扫描


def start_idle_compactor() -> None:
    """全局只启动一次空闲压缩守护线程。"""
    global _compactor_started
    with _compactor_lock:
        if not _compactor_started:
            IdleCompactor().start()
            _compactor_started = True


# ---------------------------------------------------------------------------
# 长期记忆更新
# ---------------------------------------------------------------------------


def _update_memory_md(user_id: str, messages: list) -> None:
    """
    根据对话内容重写这个用户的长期记忆（以前是全局 MEMORY.md，现在每个用户一份）。
    LLM 读取现有内容 + 新对话，输出更新后的完整 Markdown。
    """
    # 同一用户同一时间只有一个压缩在跑（_in_progress），读-改-写不会互相覆盖
    _rewrite_memory_md(user_id, messages)


def _rewrite_memory_md(user_id: str, messages: list) -> None:
    from core.llm import LLMClient

    existing = get_memory(user_id)

    dialog_text = ""
    for m in messages:
        if m["role"] == "summary":
            role_label = "[历史摘要]"
        elif m["role"] == "user":
            role_label = "用户"
        else:
            role_label = "AI"
        content = m.get("content", "")
        if m.get("tools"):
            content = format_tool_notes(m["tools"]) + str(content)
        if isinstance(content, list):
            content = " ".join(
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in content
            )
        ts = m.get("timestamp", "")
        dialog_text += f"[{ts}] {role_label}：{content}\n"

    prompt = f"""请根据以下对话内容，更新用户的长期记忆文件。

要求：
- 保留并合并现有记忆中仍然有效的内容
- 从新对话中提取：用户偏好、重要事实、习惯、项目信息等
- 删除已过时或被新信息覆盖的条目
- 用 Markdown 格式输出，分 ## 标题分类
- 内容简洁，每条一行，不超过 200 字总计
- 只输出 Markdown 内容本身，不要任何解释

现有记忆：
{existing if existing else '（空）'}

新对话：
{dialog_text}

更新后的记忆："""

    llm = LLMClient()
    response = llm.chat(
        [
            {"role": "system", "content": "你是一个专门维护用户长期记忆的助手。"},
            {"role": "user", "content": prompt},
        ]
    )
    new_content = response.content.strip()
    if new_content:
        set_memory(user_id, new_content)
        print(f"  [Dream] 用户 {user_id} 的长期记忆已更新")


def _summarize(messages: list) -> str:
    """
    调用 LLM，把一段对话历史压缩成文字摘要。
    使用独立的一次性调用，不影响用户对话流。
    """
    from core.llm import LLMClient

    # 把消息整理成可读文本
    dialog_text = ""
    for m in messages:
        if m["role"] == "summary":
            role_label = "[历史摘要]"
        elif m["role"] == "user":
            role_label = "用户"
        else:
            role_label = "AI"
        ts = m.get("timestamp", "")
        content = m.get("content", "")
        if m.get("tools"):
            content = format_tool_notes(m["tools"]) + str(content)
        if isinstance(content, list):
            # tool_use 等复杂结构，取文字部分
            content = " ".join(
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in content
            )
        prefix = f"[{ts}] " if ts else ""
        dialog_text += f"{prefix}{role_label}：{content}\n"

    prompt = f"""请将以下对话历史压缩成一段简洁的摘要。

要求：
- 保留：用户的重要偏好、关键事实、重要决策、设置的提醒
- 忽略：简单的问候、重复的内容、不重要的闲聊
- 用第三人称描述（例如"用户询问了..."）
- 尽量简洁，100字以内

对话历史：
{dialog_text}

摘要："""

    llm = LLMClient()
    response = llm.chat(
        [
            {
                "role": "system",
                "content": "你是一个专门负责压缩对话历史的助手，请生成简洁准确的摘要。",
            },
            {"role": "user", "content": prompt},
        ]
    )
    return response.content.strip()
