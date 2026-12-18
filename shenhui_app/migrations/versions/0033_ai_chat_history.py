"""0033: 智能助手手动保存的历史会话（2026-12-18）。

- ``ai_chat_sessions``：用户手动保存的会话头（仅本人可见，逻辑删除）；
- ``ai_chat_messages``：会话里的用户/助手消息，按 id 顺序追加。

默认聊天不落库；只有用户点击「保存对话」才写入这两张表。与既有未启用的
``ai_conversations`` 审计表相互独立，不改动其结构与数据。

幂等：CREATE TABLE / CREATE INDEX IF NOT EXISTS，可重入；downgrade 只删本次
新建的两张表与索引（新表无历史存量数据）。
"""

import sqlalchemy as sa
from alembic import op

revision = "0033_ai_chat_history"
down_revision = "0032_requirement_batch2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "CREATE TABLE IF NOT EXISTS ai_chat_sessions ("
        "id SERIAL PRIMARY KEY, "
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "title VARCHAR(120) NOT NULL, "
        "is_deleted BOOLEAN NOT NULL DEFAULT false, "
        "created_at TIMESTAMP NOT NULL DEFAULT now(), "
        "updated_at TIMESTAMP NOT NULL DEFAULT now()"
        ")"
    ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_ai_chat_sessions_user_updated "
        "ON ai_chat_sessions (user_id, updated_at)"
    ))
    bind.execute(sa.text(
        "CREATE TABLE IF NOT EXISTS ai_chat_messages ("
        "id SERIAL PRIMARY KEY, "
        "session_id INTEGER NOT NULL REFERENCES ai_chat_sessions(id) ON DELETE CASCADE, "
        "role VARCHAR(16) NOT NULL, "
        "content TEXT NOT NULL, "
        "created_at TIMESTAMP NOT NULL DEFAULT now()"
        ")"
    ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_ai_chat_messages_session "
        "ON ai_chat_messages (session_id, id)"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("DROP INDEX IF EXISTS ix_ai_chat_messages_session"))
    bind.execute(sa.text("DROP INDEX IF EXISTS ix_ai_chat_sessions_user_updated"))
    bind.execute(sa.text("DROP TABLE IF EXISTS ai_chat_messages"))
    bind.execute(sa.text("DROP TABLE IF EXISTS ai_chat_sessions"))
