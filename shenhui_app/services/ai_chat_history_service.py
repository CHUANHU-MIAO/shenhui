"""智能助手「手动保存」的历史会话服务（2026-12-18）。

口径：
* 默认提问不落库，只沿用浏览器内存里的临时对话；
* 用户点「保存对话」时才把当前全部 user/assistant 消息写入 ``ai_chat_sessions``
  / ``ai_chat_messages``；
* 历史会话仅创建者本人可见、可续聊、可导出、可逻辑删除；跨用户访问一律当作
  不存在（返回 None / 由蓝图 404），不泄露是否存在；
* 续聊时由服务端从数据库读取该会话的近期消息注入模型上下文，权限和工具调用
  仍按当前登录人实时校验（不冻结旧权限）。
"""
from __future__ import annotations

import re
from datetime import datetime

from extensions import db
from models import AiChatMessage, AiChatSession

MAX_SAVED_MESSAGES = 200
MAX_MESSAGE_CHARS = 20000
MAX_TITLE_CHARS = 48
#: 每次续聊最多注入多少条历史消息（user + assistant 计）；与前端临时对话窗口一致。
CONTEXT_MESSAGES = 20


class ChatHistoryError(ValueError):
    """会话内容不合法，携带给用户的中文提示。"""


def clean_messages(raw):
    """把请求里的消息收敛为 [{role, content}]，忽略未知字段与空消息。"""
    if not isinstance(raw, list):
        raise ChatHistoryError("对话内容格式不正确")
    if len(raw) > MAX_SAVED_MESSAGES:
        raise ChatHistoryError(f"单次最多保存 {MAX_SAVED_MESSAGES} 条消息")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item.get("content")
        if content is None:
            continue
        content = str(content)
        if not content.strip():
            continue
        if len(content) > MAX_MESSAGE_CHARS:
            content = content[:MAX_MESSAGE_CHARS]
        out.append({"role": role, "content": content})
    return out


def make_title(messages, fallback="智能助手对话"):
    """用第一条用户消息生成会话标题（压缩空白、截断）。"""
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        if item.get("role") != "user":
            continue
        text = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
        if not text:
            continue
        if len(text) > MAX_TITLE_CHARS:
            text = text[:MAX_TITLE_CHARS] + "…"
        return text[:120]
    return fallback


def _clean_title(title, messages):
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        text = make_title(messages)
    return text[:120]


def list_sessions(user_id, limit=50):
    """当前用户未删除的历史会话，最近更新的在前。"""
    return (AiChatSession.query
            .filter_by(user_id=user_id, is_deleted=False)
            .order_by(AiChatSession.updated_at.desc(), AiChatSession.id.desc())
            .limit(limit).all())


def get_session(user_id, session_id):
    """按 (会话 ID, 当前用户) 取会话；不存在、已删除或不是本人一律 None。"""
    try:
        sid = int(session_id)
    except (TypeError, ValueError):
        return None
    return (AiChatSession.query
            .filter_by(id=sid, user_id=user_id, is_deleted=False)
            .first())


def create_session(user_id, raw_messages, title=None):
    """把当前对话手动保存为一个新会话（flush，不 commit；调用方掌握事务）。"""
    messages = clean_messages(raw_messages)
    if not messages:
        raise ChatHistoryError("当前对话还没有可保存的内容")
    if not any(m["role"] == "user" for m in messages):
        raise ChatHistoryError("当前对话还没有用户提问，暂不能保存为历史会话")
    now = datetime.now()
    session = AiChatSession(
        user_id=user_id,
        title=_clean_title(title, messages),
        is_deleted=False,
        created_at=now,
        updated_at=now,
    )
    db.session.add(session)
    db.session.flush()
    for item in messages:
        db.session.add(AiChatMessage(
            session_id=session.id, role=item["role"],
            content=item["content"], created_at=now,
        ))
    db.session.flush()
    return session


def append_turn(session, question, reply):
    """给已保存会话追加一轮「用户提问 + 助手回复」（flush，不 commit）。"""
    q = str(question or "")
    a = str(reply or "")
    if not q.strip() or not a.strip():
        return 0
    now = datetime.now()
    db.session.add(AiChatMessage(
        session_id=session.id, role="user",
        content=q[:MAX_MESSAGE_CHARS], created_at=now,
    ))
    db.session.add(AiChatMessage(
        session_id=session.id, role="assistant",
        content=a[:MAX_MESSAGE_CHARS], created_at=now,
    ))
    session.updated_at = now
    db.session.flush()
    return 2


def delete_session(session):
    """逻辑删除会话（保留数据库记录，列表与访问不再返回）。"""
    session.is_deleted = True
    session.updated_at = datetime.now()
    db.session.flush()
    return session


def history_for_model(session, limit=CONTEXT_MESSAGES):
    """从数据库取该会话最近的 user/assistant 消息，转为 ai_gateway 格式。"""
    if session is None:
        return []
    rows = (AiChatMessage.query
            .filter_by(session_id=session.id)
            .order_by(AiChatMessage.id.asc()).all())
    return [
        {"role": row.role, "content": row.content}
        for row in rows if row.role in ("user", "assistant")
    ][-limit:]


def serialize_session(session):
    """给前端/接口的会话 JSON（时间转字符串，仅含当前用户自己的会话）。"""
    fmt = "%Y-%m-%d %H:%M:%S"
    return {
        "id": session.id,
        "title": session.title,
        "created_at": session.created_at.strftime(fmt) if session.created_at else "",
        "updated_at": session.updated_at.strftime(fmt) if session.updated_at else "",
        "messages": [
            {
                "role": m.role,
                "content": m.content,
                "created_at": m.created_at.strftime(fmt) if m.created_at else "",
            }
            for m in session.messages if m.role in ("user", "assistant")
        ],
    }


def render_markdown(title, raw_messages, exported_at=None, user_name=""):
    """把当前对话渲染为完整 Markdown（含标题、导出信息、全部消息）。"""
    messages = clean_messages(raw_messages)
    if not messages:
        raise ChatHistoryError("当前对话还没有可导出的内容")
    stamp = exported_at or datetime.now()
    lines = [f"# {_clean_title(title, messages)}", ""]
    if user_name:
        lines.append(f"- 用户：{user_name}")
    lines.append(f"- 导出时间：{stamp:%Y-%m-%d %H:%M:%S}")
    lines.append(f"- 消息数：{len(messages)}")
    lines.extend(["", "---", ""])
    for index, item in enumerate(raw_messages if isinstance(raw_messages, list) else [], 1):
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        content = item.get("content")
        if content is None or not str(content).strip():
            continue
        role_label = "用户" if item.get("role") == "user" else "智能助手"
        at = str(item.get("created_at") or "").strip()[:32]
        heading = f"## {role_label}"
        if at:
            heading += f" · {at}"
        lines.extend([heading, "", str(content)[:MAX_MESSAGE_CHARS], ""])
    return "\n".join(lines).rstrip() + "\n"
